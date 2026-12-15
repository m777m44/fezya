#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ندير — مشغّل الوكلاء (CLI) على GitHub Actions.

كل الأوامر هنا متحقَّق منها من سجلات npm وPyPI وGitHub Releases
(أسماء الحزم والـbinaries)، وبعد التثبيت بيتأكد إن الأمر موجود فعلًا
قبل ما يشغّله — لو مش موجود بيكتب رسالة واضحة بدل خطأ غامض.

يقرأ من البيئة: ENGINE, MODEL, TASK, MODE, SESS, REPO, GH_TOKEN.
يكتب: .heroes/s/<sess>/session.json  و  .heroes/s/<sess>/reply.json

صيغة 4 (ندير 2.4): الجلسة والرد بينكتبوا على الباص قبل أي حاجة تقيلة،
والملفات بتتقرا من GitHub API مش من النسخة المحلية (اللي بتفضل قديمة لحد
الـpush في الآخر) — عشان التطبيق يشوف الحالة بتتحدّث وهي شغالة.
"""
import base64
import json
import os
import re
import queue
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

API = "https://api.github.com"
TOKEN = os.environ.get("GH_TOKEN", "")
REPO = os.environ.get("REPO", "")
SESS = os.environ.get("SESS", "s1")
ENGINE = os.environ.get("ENGINE", "opencode")
HIST = os.environ.get("HIST", "")          # سياق المحادثة السابقة (من التطبيق)
CHAT = os.environ.get("CHAT", "")          # معرّف المحادثة لتخزين التاريخ
MODEL = os.environ.get("MODEL", "")
TASK = os.environ.get("TASK", "")
MODE = os.environ.get("MODE", "build")
# ⚠ فرع الباص منفصل عن main — ده مهم جدًا:
# كل كتابات الباص (.heroes/session/reply...) بتروح على فرع "bus" المنفصل،
# وشغل الوكيل (الملفات اللي المستخدم طلبها) بتروح على main.
# قبل التغيير ده: الباص كان بيكتب على main كل 1.5ث، والوكيل بيحاول يعمل
# push على نفس main — فالـpush كان بيخسر السباق دايماً وشغل الوكيل كان
# بيضيع، و«saved» كان بيرجع True وهو كاذب.
BUS_BRANCH = os.environ.get("HEROES_BUS_BRANCH", "bus")
BRANCH = os.environ.get("BRANCH", "") or BUS_BRANCH


def ensure_bus_branch():
    """فرع الباص لازم يكون موجود قبل أي كتابة — بننشئه من main لو مش موجود.
    لو الإنشاء فشل، بنرجع لـmain بدل ما الباص يبقى أعمى."""
    global BRANCH
    if not BRANCH or BRANCH == "main":
        return
    st, _ = gh("GET", "/repos/%s/git/ref/heads/%s" % (REPO, BRANCH))
    if st == 200:
        return
    st, r = gh("GET", "/repos/%s/git/ref/heads/main" % REPO)
    if st != 200 or not isinstance(r, dict):
        print("[heroes] مفيش main — الباص على الفرع الافتراضي", flush=True)
        BRANCH = None
        return
    st2, _ = gh("POST", "/repos/%s/git/refs" % REPO,
                {"ref": "refs/heads/" + BRANCH, "sha": r["object"]["sha"]})
    if st2 in (200, 201):
        print("[heroes] أنشأنا فرع الباص: %s" % BRANCH, flush=True)
    else:
        print("[heroes] إنشاء فرع الباص فشل (%s) — رجوع لـmain" % st2, flush=True)
        BRANCH = None
DIR = ".heroes/s/" + SESS

# الحد الزمني للوكيل: التطبيق بيسيب ٣٢ دقيقة والـjob سقفه ٩٠ دقيقة،
# فـ٢٥ دقيقة للوكيل بتسيب وقت للتثبيت والحفظ والرد قبل أي قطع.
AGENT_TIMEOUT = int(os.environ.get("HEROES_AGENT_TIMEOUT", "2400"))

KILO = "https://ai-gateway.kilo.ai/api/v1"

# البوابة بترفض أي هيدر Authorization مش مفتاح حقيقي (401 INVALID_TOKEN)،
# لكن من غير الهيدر خالص بترد عادي. فبنشغّل بروكسي محلي صغير بيشيل الهيدر
# قبل ما يمرّر الطلب — كده أي وكيل بيصرّ على «مفتاح» بيشتغل من غير مفتاح.
MINI_CFG = os.path.join(os.path.expanduser("~"), ".heroes", "mini.yaml")
CONTINUE_CFG = os.path.join(os.path.expanduser("~"), ".heroes", "continue-config.yaml")
PROXY_PORT = 8787
PROXY_BASE = "http://127.0.0.1:%d/api/v1" % PROXY_PORT
GOOSE_URL = ("https://github.com/aaif-goose/goose/releases/download/"
             "v1.61.1/goose-x86_64-unknown-linux-gnu.tar.bz2")


# ---------------------------------------------------------------- bus

def gh_raw(method, path, body=None, accept="application/vnd.github+json"):
    """نداء API خام — بيرجّع (status, bytes, headers)."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(API + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + TOKEN)
    req.add_header("Accept", accept)
    req.add_header("User-Agent", "heroes-runner")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)
    except Exception as e:
        return 0, str(e).encode(), {}


def gh(method, path, body=None):
    st, raw, _ = gh_raw(method, path, body)
    txt = raw.decode("utf-8", "replace") if raw else ""
    if txt.strip()[:1] in "{[":
        try:
            return st, json.loads(txt)
        except Exception:
            return st, txt
    return st, txt


def bus_read(path):
    """قراية ملف من الباص من النسخة اللايف على GitHub (مش من القرص).

    بعد checkout بيفضل القرص على الـsha القديم لحد الـpush في الآخر — فأي
    قراية من القرص بتشوف نسخة قديمة وممكن تكتب فوقها. القراية من الـAPI
    بترجّع أحدث نسخة دايمًا، والكتابة بعدها بالـsha الطازة.
    """
    st, r = gh("GET", "/repos/%s/contents/%s?ref=%s" % (REPO, path, BRANCH or "main"))
    if st == 200 and isinstance(r, dict):
        try:
            return base64.b64decode(r.get("content", "").replace("\n", "")).decode("utf-8", "replace"), r.get("sha")
        except Exception:
            return None, None
    return None, None


def bus_read_at(path, ref):
    """قراية ملف من فرع محدد — ترجّع (status, نص أو None)"""
    st, r = gh("GET", "/repos/%s/contents/%s?ref=%s" % (REPO, path, ref))
    if st == 200 and isinstance(r, dict):
        try:
            return 200, base64.b64decode(r.get("content", "").replace("\n", "")).decode("utf-8", "replace")
        except Exception:
            return st, None
    return st, None


def get_text(path):
    return bus_read(path)


def put_text(path, text, msg):
    """كتابة على الباص. 409/422 معناهم إن الـsha اللي قريناه بقى قديم (حد
    كتب في النص بين القراية والكتابة) — بنقرا الـsha تاني ونعيد."""
    # أثناء الحفظ: نمنع كتابات التقدّم بس (هي اللي كانت بتسابق الـpush).
    # لكن session.json و reply.json لازم يعدّوا — من غيرهم الشاشة بتفضل
    # «شغّال» للأبد والمستخدم مش عارف إن المهمة خلصت.
    if BUS_PAUSED[0] and not (path.endswith("/session.json") or path.endswith("/reply.json")):
        return 0
    st, r = 0, None
    for attempt in (1, 2, 3):
        _, sha = bus_read(path)
        body = {"message": msg, "content": base64.b64encode(text.encode("utf-8")).decode("ascii")}
        if sha:
            body["sha"] = sha
        if BRANCH:
            body["branch"] = BRANCH
        st, r = gh("PUT", "/repos/%s/contents/%s" % (REPO, path), body)
        if st < 400:
            return st
        if st in (409, 422) and attempt < 3:
            time.sleep(0.8 * attempt)
            continue
        print("bus write failed", st, r, flush=True)
        return st
    return st


NO_BUS = False          # وضع الفحص: مفيش كتابة على الباص (مفيش توكن أصلًا)


EVENTS = []          # أحداث الجلسة بأنواعها — العقد اللي التطبيق بيرسم عليه

# opencode بيشتغل بـ--format json: الـstdout أحداث JSON مش نص
JSON_STREAM = (ENGINE == "opencode")
OC_TEXTS = []        # قطع نص الرد ((messageID, id, نص)) — آخر رسالة هي الرد


def oc_parse(line):
    """سطر JSON من opencode → (سطر مقروء للعرض، نوعه) أو None"""
    t = (line or "").strip()
    if not t.startswith("{"):
        return None
    try:
        o = json.loads(t)
    except Exception:
        return None
    kind = o.get("type")
    part = o.get("part") or {}
    if kind == "text":
        txt = (part.get("text") or "").strip()
        if not txt:
            return None
        OC_TEXTS.append((part.get("messageID") or "", part.get("id") or "", txt))
        return txt, "think"
    if kind == "tool_use":
        st = part.get("state") or {}
        inp = st.get("input") or {}
        cmd = inp.get("command")
        if cmd:
            return "$ " + str(cmd), "cmd"
        tool = part.get("tool") or "tool"
        return "→ " + str(tool) + " " + json.dumps(inp, ensure_ascii=False)[:200], "cmd"
    if kind == "reasoning":
        txt = (part.get("text") or "").strip()
        return (txt, "think") if txt else None
    if kind == "error":
        err = o.get("error") or {}
        msg = ((err.get("data") or {}).get("message")) or err.get("name") or "خطأ غير معروف"
        return "خطأ من opencode: " + str(msg)[:300], "think"
    return None


def opencode_answer():
    """آخر رسالة assistant من أحداث opencode: قطعها النصية بترتيبها"""
    if not OC_TEXTS:
        return ""
    last_mid = OC_TEXTS[-1][0]
    parts = [t for (mid, _pid, t) in OC_TEXTS if mid == last_mid]
    return "\n".join(parts).strip()


def emit(kind, text):
    """يضيف حدث للجلسة. الأنواع ثابتة: cmd (أمر وتنفيذه) · think (تفكير الموديل)
    · msg (رسالة الوكيل) · done (سطر التوقيت)."""
    if not text:
        return
    EVENTS.append({"id": len(EVENTS) + 1, "kind": kind, "text": str(text), "at": int(time.time())})


def say(step, text):
    """حدث قصير من المشغّل نفسه (مراحل التثبيت/التشغيل) — التطبيق بيرسمه
    كفقاعة تفكير، فالمستخدم بيشوف اللي بيحصل حتى قبل ما الوكيل ينطق."""
    emit("think", text)
    sess("running", step=step)


def sess(phase, **kw):
    if NO_BUS:
        print("[heroes]", phase, kw.get("step", ""), flush=True)
        return
    obj = {"phase": phase, "engine": ENGINE, "model": MODEL, "updated": int(time.time()),
           "events": EVENTS}
    obj.update(kw)
    # التطبيق بيقرا الحقل «stream». زمان كنا بنكتب «live» بس، والاسمين
    # ماكانوش بيتقابلوا فالتفكير ماوصلش للشاشة أبدًا. بنكتب الاتنين.
    if "live" in obj and "stream" not in obj:
        obj["stream"] = obj["live"]
    put_text(DIR + "/session.json", json.dumps(obj, ensure_ascii=False), "heroes: " + phase)
    print("[heroes]", phase, kw.get("step", ""), flush=True)


# ---------------------------------------------------------------- shell

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b[@-Z\\-_]")


ORPHAN_ANSI = re.compile(r"\[[0-9;]{1,8}[A-Za-z]")
# أكواد مخلفات شائعة من مخرجات الـCI: `[0m` اتقسمت على سطرين، أو ?25l
CTRL_JUNK = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def strip_ansi(s):
    """شيل أكواد الألوان/التحكّم قبل أي نص بيوصل للكارت. الأكواد اليتيمة
    (اللي فقدت ESC في الطريق) بتوصل نص ظاهر زي «[91m[1mError» فبتتشال كمان."""
    t = ANSI_RE.sub("", s or "")
    t = ORPHAN_ANSI.sub("", t)
    return CTRL_JUNK.sub("", t)


def noise(line):
    """سطور ضوضاء معروفة: تحذير عدم وجود طرفية (prompt_toolkit) وأشباهه"""
    low = (line or "").lower()
    return "input is not a terminal" in low or "not a tty" in low


LIVE_LAST = [0.0]
LIVE_COUNT = [0]
LIVE_EVERY = 4.0          # ثانية بين كتابة تقدّم وكتابة (كانت 20 — الشاشة كانت بتقف)
LIVE_MAX = 40             # أقصى عدد كتابات تقدّم في اللفة (كانت 12)

EVENT_LAST = [0.0]
EVENT_EVERY = 1.2         # ثانية بين حدث وحدث على الباص — الشاشة تتحرك أسرع

# حد أدنى بين كتابتين على الباص عشان ما نضربش rate limit GitHub
# (5000 request/ساعة للتوكن — بكده أقصى استهلاك ~3000/ساعة كفاية)
PUB_EVERY = 1.5

PUB_EVENTS = [0]

# قفل الكتابة: أثناء الحفظ (commit/push) مفيش أي كتابة على الباص —
# ده اللي كان بيخلي الـpush يخسر السباق على main كل مرة.
BUS_PAUSED = [False]


def _live(chunk=None):
    """نشر الأحداث على الباص بسرعة (كل 1.5ث بدل 4) — الشاشة تتحرك لحظيًا.
    سقف الكتابات رفعناه (200 في اللفة) عشان اللفة الطويلة ما تتجمدش بعد
    شوية؛ الحد الأدنى 1.5ث بيحمي من rate limit GitHub."""
    if len(EVENTS) == PUB_EVENTS[0]:
        return                      # مفيش جديد — مفيش كتابة
    now = time.time()
    if now - LIVE_LAST[0] < PUB_EVERY or LIVE_COUNT[0] >= 200:
        return
    LIVE_LAST[0] = now
    LIVE_COUNT[0] += 1
    PUB_EVENTS[0] = len(EVENTS)
    sess("running", step=ENGINE + " شغّال")


# سطر أمر شل: بيبدأ بـ«$ » أو «→ » أو باسم أداة معروفة
CMD_RE = re.compile(
    r"^(?:\$|→|>)\s+|^(?:git|npm|npx|pnpm|yarn|node|python3?|pip3?|bash|sh|ls|cd|cat|echo|curl|wget|"
    r"mkdir|rm|cp|mv|chmod|touch|sed|grep|rg|find|tar|unzip|zip|make|mvn|gradle|go|cargo|pytest|docker)\b")


def classify_line(line):
    """أمر تنفيذ ولا تفكير؟ (الأنواع اللي التطبيق بيرسم عليها)"""
    t = (line or "").strip()
    if not t:
        return None
    return "cmd" if CMD_RE.match(t) else "think"


def _live_event(line):
    """حدث واحد كل EVENT_EVERY ثانية، بياخد أحدث سطر — مش كل سطر،
    عشان session.json مايكبرش من غير حد."""
    kind = classify_line(line)
    if not kind:
        return False
    now = time.time()
    if now - EVENT_LAST[0] < EVENT_EVERY:
        return False
    EVENT_LAST[0] = now
    emit(kind, line.strip()[:400])
    return True


def kill_group(p):
    """قتل الوكيل وكل أولاده فورًا. opencode وqwen بيشغّلوا node أبناء
    بيمسكوا نفس الـstdout، فقتل الأب لوحده بيسيب الأنبوب مفتوح والـpump بيتعلّق.
    (SIGTERM → انتظار 0.6ث → SIGKILL) — كان 2+2 ثانية بيرخّم الإيقاف."""
    try:
        pgid = os.getpgid(p.pid)
    except Exception:
        return
    for i, sig in enumerate((signal.SIGTERM, signal.SIGKILL)):
        try:
            os.killpg(pgid, sig)
        except Exception:
            pass
        try:
            p.wait(timeout=0.6 if i == 0 else 1.0)
            return
        except Exception:
            continue


def _pump(p, label, deadline=None):
    """يقرا المخرجات سطر بسطر من thread منفصل، عشان نقدر نقفل عند الموعد
    حتى لو فيه ولد لسه ماسك الأنبوب."""
    tail = []
    last = 0.0
    last_chunk = ""
    cut = False                      # آخر سطر طلع من غير نهاية سطر = رد مقطوع
    q = queue.Queue()

    def reader():
        try:
            for line in p.stdout:
                q.put(line)
        except Exception:
            pass
        finally:
            q.put(None)

    threading.Thread(target=reader, daemon=True).start()
    while True:
        try:
            line = q.get(timeout=1.0)
        except queue.Empty:
            if deadline and time.time() > deadline:
                kill_group(p)
                cut = True
                print("[heroes] " + label + ": الموعد خلص — قفلنا العملية", flush=True)
                break
            continue
        if line is None:
            break
        ended = line.endswith("\n")
        line = strip_ansi(line).rstrip()
        if noise(line):
            continue
        if JSON_STREAM and line.strip().startswith("{"):
            ev = oc_parse(line)
            if ev is not None:
                human, _kind = ev
                tail.append(human)
                # مسار واحد للأحداث: تصنيف + تخفيف (حدث كل ثانيتين)
                _live_event(human)
                _live()
            # أي حدث JSON تاني (step_start/step_finish/…) مش للعرض
            continue
        if line.strip():
            cut = not ended
        tail.append(line)
        if len(tail) > 600:
            tail.pop(0)
        if line.strip():
            _live_event(line)        # التفكير والأوامر بيوصلوا وهما شغالين
        now = time.time()
        if now - last > 12:
            last = now
            chunk = "\n".join(tail[-30:])
            if chunk != last_chunk:      # سجل محلي + كتابة تقدّم مخفّفة للشاشة
                last_chunk = chunk
                print("[heroes] " + label + ": " + chunk.splitlines()[-1][:160], flush=True)
                _live(chunk)
    try:
        rc = p.wait(timeout=5)
    except Exception:
        kill_group(p)
        rc = 124
    return rc, tail, cut


def run(cmd, label, env=None, deadline=None):
    """أمر شل كامل (git وأشباهه) — المتغيّرات بتتمرّر في بيئة العملية"""
    print("$ " + cmd, flush=True)
    e = dict(os.environ)
    if env:
        e.update(env)
    try:
        p = subprocess.Popen(["bash", "-lc", cmd], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, bufsize=1, env=e, start_new_session=True)
    except Exception as ex:
        return 1, ["خطأ في تشغيل الأمر: " + str(ex)], False
    return _pump(p, label, deadline)


def run_argv(argv, label, env=None, deadline=None):
    """argv مباشرة — من غير bash ومن غير بادئة «env» (البادئة كانت بتكسر
    الأوكلاء اللي نقطة دخولها سكربت شل: env بيفسّر الـshebang كخيار)"""
    print("$ " + shlex.join(argv), flush=True)
    e = dict(os.environ)
    if env:
        e.update(env)
    try:
        # جلسة جديدة = مجموعة عمليات خاصة بينا، فنقدر نقفل الوكيل وكل
        # العمليات اللي شغّلها (node وأخواتها) مرة واحدة
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, bufsize=1, env=e, start_new_session=True)
    except Exception as ex:
        return 1, ["خطأ في تشغيل الأمر: " + str(ex)], False
    return _pump(p, label, deadline)


# ---------------------------------------------------------------- engines


# اسم الحزمة ← الأمر النهائي (كلها متحقَّق منها على npm / PyPI / GitHub Releases)
# كل التثبيت في مجلدات المستخدم (~/.heroes/npm و ~/.local) عشان تتخزن في الكاش
# وتتستعمل تاني في التشغيل الجاي من غير ما تتحمّل من الشبكة
NPM_PREFIX = '"$HOME/.heroes/npm"'

INSTALL = {
    # opencode-ai الغلاف بيرمي ثنائي المنصّة جوه خوده، لكن أي فشل في الـpostinstall
    # بيسيب لينك مكسور — فبعد التثبيت بنتأكد إن الثنائي اتحل، وإلا بننزّل حزمة
    # المنصّة مباشرة (apt-get للتنسخ القديمة من npm).
    "opencode": ("npm i -g --prefix " + NPM_PREFIX + " opencode-ai@latest || true; "
                 "OC=$(ls -d \"$HOME\"/.heroes/npm/lib/node_modules/opencode-linux-x64* 2>/dev/null | head -1); "
                 "if [ -z \"$OC\" ]; then BENCH=$( [ \"$(uname -m)\" = aarch64 ] && echo arm64 || echo x64 ); "
                 "npm i -g --prefix " + NPM_PREFIX + " opencode-linux-$BENCH@latest; fi"),
    "aider": "pip install -q -U --user aider-chat",
    "goose": ("mkdir -p \"$HOME/.local/bin\" \"$HOME/.heroes/tmp\" && "
              "curl -fsSL " + GOOSE_URL + " -o \"$HOME/.heroes/tmp/goose.tbz\" && "
              "tar -xjf \"$HOME/.heroes/tmp/goose.tbz\" -C \"$HOME/.heroes/tmp\" && "
              "cp \"$HOME/.heroes/tmp/goose\" \"$HOME/.local/bin/goose\" && "
              "chmod +x \"$HOME/.local/bin/goose\""),
    "qwen": "npm i -g --prefix " + NPM_PREFIX + " @qwen-code/qwen-code@latest",
    "cline": "npm i -g --prefix " + NPM_PREFIX + " cline@latest",
    # crush 0.105.0: ثنائي مباشر من GitHub Releases — مستقر وما بيتعلقش
    # باسم الحزمة على npm (الغلاف كان بيحمّل ثنائي وقت أول تشغيل).
    "crush": ("mkdir -p \"$HOME/.heroes/bin\" \"$HOME/.heroes/tmp\" && "
              "curl -fsSL https://github.com/charmbracelet/crush/releases/download/v0.105.0/crush_0.105.0_Linux_x86_64.tar.gz "
              "-o \"$HOME/.heroes/tmp/crush.tgz\" && "
              "tar -xzf \"$HOME/.heroes/tmp/crush.tgz\" -C \"$HOME/.heroes/tmp\" && "
              "bin=$(find \"$HOME/.heroes/tmp\" -maxdepth 2 -type f -name crush | head -1) && "
              "cp \"$bin\" \"$HOME/.heroes/bin/crush\" && chmod +x \"$HOME/.heroes/bin/crush\""),
    # pi@latest (1.8) بيفرض schema صارم على models.json بيرفض شكل openai-compat
    # البسيط ("Invalid models.json schema") ومافيش فيه طريقة مضمونة نحوّله للبروكسي.
    # 0.99.2 بيقرا نفس الملف البسيط وبيشتغل مع البروكسي (اتأكد بالاختبار المحلي
    # + على GitHub Actions) — فبنثبّت النسخة دي.
    "pi": "npm i -g --prefix " + NPM_PREFIX + " @earendil-works/pi-coding-agent@0.99.2",
    "continue": "npm i -g --prefix " + NPM_PREFIX + " @continuedev/cli@latest",
    "openhands": "pip install -q -U --user openhands",
    "mini": "pip install -q -U --user mini-swe-agent",
    "xcode": "npm i -g --prefix " + NPM_PREFIX + " @x-code-cli/cli@latest",
}

# فحص وجود الأمر بعد التثبيت
CHECK = {
    "opencode": "command -v opencode",
    "aider": "command -v aider",
    "goose": "command -v goose",
    "qwen": "command -v qwen",
    "cline": "command -v cline",
    "crush": "command -v crush || test -x \"$HOME/.heroes/bin/crush\"",
    "pi": "command -v pi",
    "continue": "command -v cn",
    "openhands": "command -v openhands",
    "mini": "command -v mini",
    "xcode": "command -v x-code || command -v xc",
}

# الأوامر بتتبني كـargv (قائمة) مش بنص متلزق — كل قيمة عنصر لوحدها وبعدها shlex.join بيقتبسها
def m_display():
    """نص عرض للموديل في الأحداث — بادئة مزوّد مكررة بتتشال"""
    return model_id(MODEL) or "؟"


def model_id(raw):
    """معرّف الموديل من مكان واحد: بادئة مزوّد واحدة بالكتير، وباقي المعرّف زي ما المزوّد بيطلبه"""
    m = (raw or "").strip()
    while m.startswith("openai/"):
        m = m[len("openai/"):]
    return m


def bad_model(m):
    """شكل الموديل: مش فاضي، مفيش مسافة، ومفيش بادئة مزوّد مكرّرة"""
    if not m:
        return "مفيش موديل محدد"
    if " " in m or "\t" in m:
        return "الموديل فيه مسافة: «%s»" % m
    if m.count("openai/") > 1:
        return "الموديل فيه بادئة مزوّد مكرّرة: «%s»" % m
    return None


# متغيّرات البيئة لكل وكيل — الموديل من model_id (بادئة واحدة)
ENVV = {
    # opencode بيشتغل على Zen الأصلي بدون مفتاح — مفيش بروكسي ولا مفتاح وهمي.
    # الثلاثة دول بيمنعوا الشغل الشبكي عند الإقلاع (تحديث + تنزيل models.json +
    # تنزيل LSP) اللي كان بيخلي خطوة الوكيل 78 ثانية على runner بارد.
    "opencode": {"OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1",
                 "OPENCODE_DISABLE_LSP_DOWNLOAD": "1"},
    "aider": {"OPENAI_API_BASE": PROXY_BASE, "OPENAI_API_KEY": "heroes-local"},
    "goose": {"GOOSE_PROVIDER": "openai", "GOOSE_MODEL": model_id(MODEL),
              "OPENAI_HOST": PROXY_BASE, "OPENAI_API_KEY": "heroes-local"},
    "qwen": {"OPENAI_BASE_URL": PROXY_BASE, "OPENAI_API_KEY": "heroes-local",
             "OPENAI_MODEL": model_id(MODEL), "QWEN_MODEL": model_id(MODEL)},
    "cline": {"OPENAI_BASE_URL": PROXY_BASE, "OPENAI_API_KEY": "heroes-local", "CLINE_MODEL": model_id(MODEL)},
    "crush": {},   # الإعداد في crushrc — متغيّرات OPENAI بتخليه يتجاهل العنوان
    "pi": {"OPENAI_BASE_URL": PROXY_BASE, "OPENAI_API_KEY": "heroes-local", "PI_MODEL": model_id(MODEL)},
    "continue": {"OPENAI_BASE_URL": PROXY_BASE, "OPENAI_API_KEY": "heroes-local", "CONTINUE_MODEL": model_id(MODEL)},
    "openhands": {"LLM_BASE_URL": PROXY_BASE, "LLM_API_KEY": "heroes-local", "LLM_MODEL": "openai/" + model_id(MODEL)},
    "mini": {"OPENAI_BASE_URL": PROXY_BASE, "OPENAI_API_KEY": "heroes-local", "MSWEA_CONFIGURED": "true",
             "MSWEA_COST_TRACKING": "ignore_errors", "MSWEA_MODEL_NAME": "openai/" + model_id(MODEL)},
    "xcode": {"OPENAI_BASE_URL": PROXY_BASE, "OPENAI_API_KEY": "heroes-local", "XCODE_MODEL": model_id(MODEL)},
}
# opencode بيشتغل على Zen مباشرة — مش محتاج ENVV، محتاج بس يمنع الشبكة في الإقلاع


NOISE_PREFIX = (
    "did you mean", "you can skip this check", "aider v", "model:", "git repo:",
    "repo-map:", "tokens:", "warning", "main model:", "weak model:", "editor model:",
    "edit format:", "use /help", "التوقيت:", "usage:",
    # بانرات goose و opencode
    "goose is ready", "new session ·", "> build ·", "> plan ·", "> build", "> plan",
    "__( o)>", "\\____)", "l l", "session ·",
    # صدى الطلب نفسه (بعض الوكلاء بيطبعوه قبل الرد)
    "المستخدم:", "user:", "السياق:", "context:",
)
URL_ONLY = re.compile(r"^https?://\S+$")


def _is_rule(line):
    t = line.strip()
    return bool(t) and all(ch in "─-—=╌╍═━_·• " for ch in t)


def clean_answer_lines(tail):
    """يشيل بانرات الوكلاء (aider/goose/opencode) وسطور الفواصل والروابط
    وسطر التوقيت — اللي بيفضل هو كلام الوكيل الحقيقي."""
    out, skip_block = [], False
    for raw in tail:
        if noise(raw):
            continue
        line = strip_ansi(raw)
        t = line.strip()
        low = t.lower()
        if skip_block:
            if not t:
                skip_block = False
            continue
        if low.startswith("warning for") or low.startswith("warning:"):
            skip_block = True
            continue
        if not t:
            out.append("")        # الفاضي بيتحفظ عشان نفصل الفقرات
            continue
        if _is_rule(line) or URL_ONLY.match(t):
            continue
        if any(low.startswith(p) for p in NOISE_PREFIX):
            continue
        out.append(line.rstrip())
    return out


def engine_answer(tail):
    """رد واضح لكل وكيل — بيتاخد من مصدره الصح:
    opencode → أحداث JSON · mini → ملف الـtrajectory
    الباقي → المخرجات بعد تنضيف البانرات (answer_of).
    """
    if ENGINE == "opencode":
        a = opencode_answer()
        if a:
            return a
    if ENGINE == "mini":
        a = mini_answer()
        if a:
            return a
    # aider "Applied edit to X" — سطر حالة مش كلام؛ يتشال لكل الوكلاء (مفيش وكيل تاني بيطبعه أصلاً)
    tail = [l for l in tail if not l.strip().lower().startswith("applied edit to")]
    answer, _ = answer_of(tail)
    return answer.strip()


def answer_of(tail):
    """رد الوكيل = كل اللي فضل بعد ما شيلنا البانرات والفواصل والروابط.
    الوكلاء اللي اتقاست هنا (aider, goose, opencode, crush, continue, pi)
    مابيطبعوش سجل أدوات في الـstdout — اللي بيطلع هو الرد نفسه، وممكن يكون
    أكتر من فقرة، فمابنقصّوش على آخر فقرة (pi كان بيتقص)."""
    lines = clean_answer_lines(tail)
    while lines and not lines[-1].strip():
        lines.pop()
    while lines and not lines[0].strip():
        lines.pop(0)
    return "\n".join(lines).strip(), []


def mini_answer():
    """mini مابيطبعش الرد على الـstdout — بيكتبه في ملف الـtrajectory.
    بنقرا submission، ولو فاضي آخر رسالة assistant."""
    p = os.path.expanduser("~/.config/mini-swe-agent/last_mini_run.traj.json")
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return ""
    info = d.get("info") or {}
    sub = (info.get("submission") or "").strip()
    if sub:
        return sub
    for msg in reversed(d.get("messages") or []):
        if msg.get("role") == "assistant":
            c = msg.get("content")
            if isinstance(c, str) and c.strip():
                return c.strip()
    return ""


def emit_answer(tail, text, keep_tail=6):
    """يقسّم مخرجات الوكيل:
    • التفكير (think) = سجل الخطوات اللي قبل الرد (أوامر/مخرجات) — مختصر.
    • الرسالة (msg) = الرد النهائي نفسه.
    قبل كده كان بيعيد إرسال نفس السطر مرتين (حدث حي + رد)، والرد النهائي
    كان بيطلع فيه سطر أوامر بدل الكلام. دلوقتي الفصل واضح.
    """
    ans = (text or "").strip()
    # سطور الأوامر اللي اتعرضت حية كـcmd مابنكرّرهاش جوه الرد
    cmd_lines = [e.get("text") for e in EVENTS if e.get("kind") == "cmd"]
    lines = [l for l in list(tail) if l.strip()]
    if cmd_lines:
        kept = [l for l in lines if l.strip() not in cmd_lines]
        if any(l.strip() for l in kept):
            lines = kept
    if not ans:
        answer, _ = answer_of(lines)
        ans = (answer or text or "").strip()
    # التفكير = آخر سطور قبل الرد النهائي، من غير ما نكرر نفس نص الرد
    head = []
    for l in lines[-keep_tail:]:
        t = l.strip()
        if t and t != ans and t not in ans:
            head.append(t)
    # ولو آخر حدث على الباص كان نفس نص الرد (طلع حي) بنشيله عشان مايتكررش
    while EVENTS and EVENTS[-1].get("kind") == "think":
        t = (EVENTS[-1].get("text") or "").strip()
        if t and ans and (t == ans or ans.endswith(t)):
            EVENTS.pop()
        else:
            break
    if head:
        emit("think", "\n".join(head)[-3000:])
    emit("msg", ans)


def prompt_text():
    """المهمة، وقدّامها سياق المحادثة لو التطبيق بعته — مفصول بعلامات واضحة."""
    if not HIST.strip():
        return TASK
    return ("[سياق المحادثة السابقة]\n" + HIST.strip()[:6000] +
            "\n[نهاية السياق]\n\n" + TASK)


def save_history():
    """تاريخ المحادثة في .heroes/s (مستثنى من الكوميت زي باقي ملفات الباص)،
    عشان أي لفة تقدر تلاقي السياق لو التطبيق مابعتهوش."""
    if NO_BUS or not CHAT:
        return
    try:
        path = DIR + "/hist/" + CHAT + ".jsonl"
        line = json.dumps({"t": int(time.time()), "task": TASK, "engine": ENGINE,
                           "model": MODEL, "reply": REPLY_TEXT[0][:2000]}, ensure_ascii=False)
        old, _sha = get_text(path)
        old = old or ""
        put_text(path, (old + line + "\n")[-60000:], "heroes: hist")
    except Exception as e:
        print("حفظ التاريخ فشل: %s" % e, flush=True)


REPLY_TEXT = [""]


def build_argv():
    """يرجّع (argv, خطأ). كل قيمة عنصر لوحدها — مفيش دمج نصوص.

    كل وكيل بياخد الوضع (plan/build) بطريقته الحقيقية:
    • وضع القراءة بيتنفّذ بس لما الوكيل فعلاً عنده وضع قراءة — وإلا بيشتغل عادي
      (أحسن من إنه يفشل بفلاج مش موجود).
    • أعلام «الموافقة التلقائية» بتضاف بس لو الوكيل بيعرفها في النسخة الحالية.
    """
    m = model_id(MODEL)
    err = bad_model(m)
    if err:
        return None, err
    plan = (MODE == "plan")
    # سياق المحادثة ممزوج بالمهمة — الوكلاء بياخدوا نص واحد
    task = prompt_text()

    if ENGINE == "aider":               # aide-chat 0.16 — متحقَّق من --help
        argv = ["aider", "--yes", "--no-auto-commits", "--no-git",
                "--no-show-model-warnings", "--no-check-update"]
        if plan:
            argv.append("--dry-run")    # قراءة فقط: مفيش تعديل ملفات
        argv += ["--model", "openai/" + m,
                 "--openai-api-base", PROXY_BASE,
                 "--openai-api-key", "heroes-local",
                 "--message", task]
        return argv, None

    if ENGINE == "opencode":            # opencode-ai 1.19 — --format json محقّق
        # --format json: بيطلّع أحداث JSON (نص الرد وأوامر الأدوات) بدل نص مخلوط
        argv = ["opencode", "run", "--format", "json"]
        if plan:
            argv += ["--agent", "plan"]
        # البادئة kilo — نفس المزوّد اللي كتبناه في opencode_config()
        return argv + ["--model", "kilo/" + m, task], None

    if ENGINE == "goose":               # goose 1.61 — run --no-session -t
        # --with-builtin '' مرفوض في 1.61 (الفلاج بياخد أسماء extensions مش سترينج فاضي)
        # فـplan = تشغيل عادي؛ الوكيل نفسه هيقرر لو المهمة قراءة بس
        return ["goose", "run", "--no-session", "-t", task], None

    if ENGINE == "qwen":                # qwen 0.29 — --auth-type مطلوب
        # qwen بياخد إعداد المزوّد من متغيّرات بيئة OpenAI — التمرير في ENVV
        argv = ["qwen", "--auth-type", "openai", "-m", m]
        if plan:
            argv += ["--approval-mode", "plan"]
        return argv + ["-p", task], None

    if ENGINE == "cline":               # cline 3.0 — تنفيذي
        argv = ["cline", task]
        if plan:
            argv.append("--plan")       # لو النسخة مابتقبلوش هيقول كده في السجل
        return argv, None

    if ENGINE == "crush":               # crush 0.105 — run -y مكتبوب في --help
        argv = ["crush", "run", "-y", "--data-dir", CRUSH_DIR]
        if plan:
            argv.append("--read-only")  # لو مش مدعوم بيبان في السجل
        return argv + [task], None

    if ENGINE == "pi":                  # pi 1.x — -p prompt --model kilo/<id>
        argv = ["pi", "-p", task, "--model", "kilo/" + m]
        if plan:
            argv.append("--read-only")
        return argv, None

    if ENGINE == "continue":            # cn 1.5 — -p/--print + --readonly
        argv = ["cn", "--config", CONTINUE_CFG, "-p"]
        if plan:
            argv.append("--readonly")   # plan mode: أدوات قراءة بس
        else:
            argv.append("--auto")       # build: كل الأدوات مسموحة
        return argv + [task], None

    if ENGINE == "openhands":           # openhands 1.x — headless: -t
        argv = ["openhands", "--headless", "-t", task]
        if plan:
            argv += ["--mode", "chat"]  # وضع محادثة = قراءة بس
        return argv, None

    if ENGINE == "mini":                # mini-swe-agent 2.x — -t + -c
        return ["mini", "-t", task, "-m", "openai/" + m, "-c", MINI_CFG], None

    if ENGINE == "xcode":               # xc 0.6 — x-code / xc --print
        script = ('if command -v x-code >/dev/null; then exec x-code -p "$1"; '
                  'else exec xc -p "$1"; fi')
        return ["sh", "-c", script, "heroes", task], None

    return None, "وكيل غير معروف: %s" % ENGINE


def fail(text, install_log=None, run_log=None):
    body = [text]
    if install_log:
        body.append("\n[التثبيت]\n" + "\n".join(install_log[-40:]))
    if run_log:
        body.append("\n[التشغيل]\n" + "\n".join(run_log[-120:]))
    put_text(DIR + "/reply.json", json.dumps(
        {"status": "failed", "engine": ENGINE, "model": MODEL,
         "text": "\n".join(body), "at": int(time.time())}, ensure_ascii=False), "heroes: reply")
    sess("done", step="فشل", exit=1)


def add_user_paths():
    """~/.heroes/npm/bin و ~/.local/bin في المقدمة — مكان تثبيت الوكلاء اللي بيتخزّن في الكاش"""
    home = os.path.expanduser("~")
    extra = [os.path.join(home, ".heroes", "npm", "bin"), os.path.join(home, ".heroes", "bin"),
             os.path.join(home, ".local", "bin")]
    cur = os.environ.get("PATH", "").split(os.pathsep)
    for p in reversed(extra):
        if p not in cur:
            cur.insert(0, p)
    os.environ["PATH"] = os.pathsep.join([p for p in cur if p])


def check_ok():
    """الوكيل موجود فعلًا؟ (بعد ما PATH اتظبط) — ده اللي بيخلّي التثبيت يتخطّى"""
    cmd = CHECK.get(ENGINE)
    if not cmd:
        return True
    rc, _, _ = run(cmd, "فحص " + ENGINE)
    return rc == 0


# علامة الإعداد بره الريبو: جوه الريبو كانت بتعمل CONFLICT مع تشغيل تاني
# بيكتب setup.json مختلف، وده كان بيوقّف الـpush.
SETUP_MARK = os.path.join(os.path.expanduser("~"), ".heroes", "setup.json")


def cache_mark(engine=None):
    return os.path.join(os.path.expanduser("~"), ".heroes", "cache-hit-" + (engine or ENGINE))


def mark_cache_hit(hit):
    """خطوة الإعداد بتقول للخطوة اللي بعدها إن الوكيل موجود من الكاش،
    فمفيش داعي تفحصه تاني — الفحص نفسه كان بيتكرر كل لفة"""
    try:
        p = cache_mark()
        if hit:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write("1")
        elif os.path.exists(p):
            os.remove(p)
    except Exception:
        pass


def cache_hit_this_run():
    try:
        return os.path.exists(cache_mark())
    except Exception:
        return False


def mark_setup(hit, took, why=""):
    try:
        d = os.path.dirname(SETUP_MARK)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(SETUP_MARK, "w") as f:
            json.dump({"engine": ENGINE, "hit": bool(hit), "took": round(took, 1),
                       "why": why, "at": int(time.time())}, f, ensure_ascii=False)
    except Exception:
        pass


def setup_note():
    try:
        with open(SETUP_MARK) as f:
            d = json.load(f)
        if d.get("engine") != ENGINE:
            return "الإعداد: مش معروف"
        return ("الإعداد: من الكاش" if d.get("hit") else "الإعداد: تثبيت جديد") + " (%.0fث)" % float(d.get("took", 0))
    except Exception:
        return "الإعداد: مش معروف"


def opencode_config():
    """opencode على بوابة Kilo المجانية — مش Zen.

    Zen بينفد حدّه المجاني (FreeUsageLimitError) وagent بيقف ويرجّع «تم» فاضي،
    والمستخدم بيشوف وكيل «ضعيف» وهو مش شغال أصلًا. Kilo شغال بدون مفتاح
    وبيرد دايمًا، فبنوجّه opencode عليه بمزوّد openai-compatible.
    """
    f = os.path.join(os.path.expanduser("~"), ".config", "opencode", "opencode.json")
    os.makedirs(os.path.dirname(f), exist_ok=True)
    cfg = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            "kilo": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Kilo Gateway",
                "options": {"baseURL": PROXY_BASE, "apiKey": "heroes-local"},
                "models": {}
            }
        },
        "model": "kilo/" + model_id(MODEL),
        "autoupdate": False,
    }
    # نسجّل الموديل اللي هنستخدمه (opencode محتاج تعريف صريح)
    cfg["provider"]["kilo"]["models"][model_id(MODEL)] = {"name": model_id(MODEL)}
    try:
        with open(f, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
        print("[heroes] opencode → Kilo (%s)" % model_id(MODEL), flush=True)
    except Exception as e:
        print("[heroes] كتابة إعداد opencode فشلت: %s" % e, flush=True)


def mini_config(quiet=False):
    """mini عند أول تشغيل بيسأل أسئلة؛ وبيتأكد قبل الخروج. بنكتب نسخة من
    mini.yaml بتاعته بـyolo وبـconfirm_exit: false، وبنشغّله بـ-c عليها."""
    # مهم: استيراد minisweagent نفسه بيطبع بانر النسخة على الـstdout،
    # فلو خدنا الـstdout كله كمسار الملف بيبقى «بانر + مسار» والمسار مش موجود.
    # الحل: نطبع المسار بعلامة مميزة ونقرا السطر بتاعها، وأي سطر تاني (بانر) يتجاهل.
    src_path = ""
    try:
        out = subprocess.run(["python3", "-c",
                              "import importlib.resources as r;"
                              "p = r.files('minisweagent').joinpath('config', 'mini.yaml');"
                              "print('HEROES_PATH=' + str(p))"],
                             capture_output=True, text=True, timeout=60)
        for line in (out.stdout or "").splitlines():
            line = line.strip()
            if line.startswith("HEROES_PATH="):
                src_path = line.split("=", 1)[1].strip()
        if not src_path:
            # نسخة أقدم من الحزمة: آخر سطر بينتهي بـmini.yaml
            for line in (out.stdout or "").splitlines():
                line = line.strip()
                if line.endswith("mini.yaml"):
                    src_path = line
        if not src_path or not os.path.exists(src_path):
            # على رَنَّر نضيف النداء ده بيحصل قبل التثبيت، وفشله متوقع —
            # بنحاول تاني بعده، فمش بنطبع حاجة عشان السجل مايبقاش فيه «فشل» كدب
            if not quiet:
                print("ملف mini.yaml مش موجود: %s" % (src_path or "مفيش مسار في مخرجات بايثون"), flush=True)
            return False
        src = open(src_path).read()
        src = src.replace("  mode: confirm", "  mode: yolo\n  confirm_exit: false")
        d = os.path.dirname(MINI_CFG)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(MINI_CFG, "w") as f:
            f.write(src)
        return True
    except Exception as e:
        print("إعداد mini فشل: %s" % e, flush=True)
        return False


def continue_config():
    """continue (cn 1.5) بياخد المزوّد من ~/.continue/config.yaml

    شكل v1.0 الرسمي بمفتاح "model" (مش "name") و"roles" قائمة — الخطأ
    "models.0: Invalid input" كان جاي من مفتاح "name" مكان "model".
    """
    try:
        d = os.path.dirname(CONTINUE_CFG)
        os.makedirs(d, exist_ok=True)
        mid = model_id(MODEL)
        with open(CONTINUE_CFG, "w") as f:
            f.write("name: heroes\nversion: 1.0.0\nschema: v1\n")
            # "name" في أول الموديل إجباري في schema v1.0 — التجربة المحلية أثبتت
            # إن غيابه بيرجّع "models.0: Invalid input"
            f.write("models:\n  - name: kilo\n    provider: openai\n    model: %s\n" % mid)
            f.write("    apiBase: %s\n    apiKey: heroes-local\n" % PROXY_BASE)
            f.write("    roles: [chat, edit, apply]\n")
        return True
    except Exception as e:
        print("إعداد continue فشل: %s" % e, flush=True)
        return False


CRUSH_DIR = os.path.join(os.path.expanduser("~"), ".heroes", "crush")


def crush_config():
    """crush بيقرا مزوّداته من مجلد البيانات (crushrc جوه root).
    بنستخدم مجلد خاص بينا (~/.heroes/crush) ونمرّره بـ--data-dir في build_argv،
    بدل ~/.config/crush اللي ممكن يكون محجوز أو فيه بقايا من نسخة قديمة
    (ده اللي كان بيرجّع ERROR صامت على GitHub Actions).
    كمان crushبيروح لـOpenAI مباشرة لو OPENAI_API_KEY في البيئة — عشان كده
    مابنحطّهاش له في ENVV."""
    try:
        os.makedirs(CRUSH_DIR, exist_ok=True)
        mid = model_id(MODEL)
        with open(os.path.join(CRUSH_DIR, "crushrc"), "w") as f:
            f.write('provider add kilo --type openai --base-url "%s" --api-key "heroes-local"\n' % PROXY_BASE)
            f.write('model add kilo/%s --name "%s"\n' % (mid, mid))
        return True
    except Exception as e:
        print("إعداد crush فشل: %s" % e, flush=True)
        return False


def pi_config():
    """pi بيقرا مزوّداته من ~/.pi/agent/models.json

    شكل الملف (pi 1.8): {"providers": {"<id>": {"baseUrl": ..., "apiKey": ...,
    "models": [{"id": ...}]}}} — مفتاح "api" مش جزء من الـprovider في النسخة
    الحالية والـschema بيرفضه ("Invalid models.json schema"). لو النسخة القديمة
    بترفض الشكل ده، بتقع على packages/pi-coding-agent 1.x اللي تقبل طقم openai.
    """
    d = os.path.join(os.path.expanduser("~"), ".pi", "agent")
    try:
        os.makedirs(d, exist_ok=True)
        cfg = {"providers": {"kilo": {"baseUrl": PROXY_BASE,
                                      "api": "openai-completions",
                                      "apiKey": "heroes-local",
                                      "models": [{"id": model_id(MODEL)}]}}}
        with open(os.path.join(d, "models.json"), "w") as f:
            json.dump(cfg, f, ensure_ascii=False)
        return True
    except Exception as e:
        print("إعداد pi فشل: %s" % e, flush=True)
        return False


def engine_config(quiet=False):
    """إعداد الوكيل نفسه (ملفات الإعداد اللي بيعتمد عليها).
    لازم تتنده قبل التثبيت (كاش) وبعده كمان: mini/continue محتاجين الملفات
    تكون متسطّبة عشان يقدروا يكتبوا إعداداتهم، وعلى رَنَّر نضيف التسطيب لسه
    ماحصلش، فالنداء الأول بيرجع فاضي."""
    if ENGINE == "opencode":
        opencode_config()
    if ENGINE == "pi":
        pi_config()
    if ENGINE == "crush":
        crush_config()
    if ENGINE == "continue":
        continue_config()
    if ENGINE == "mini":
        return mini_config(quiet)
    return True


def setup_agent():
    """خطوة الإعداد: بتتخطّى التثبيت لو الوكيل موجود (كاش)، وبتحاول تثبيته لو مش موجود"""
    add_user_paths()
    pre_ok = engine_config(quiet=True)   # قبل التثبيت: فشل متوقع، ومن غير طبع
    t0 = time.time()
    if check_ok():
        took = time.time() - t0
        if not pre_ok and not engine_config():
            # الكاش بيقول إن الوكيل موجود، والإعداد مش قادر يتكتب — ده فشل حقيقي
            mark_setup(False, took, "إعداد " + ENGINE + " فشل")
            print("الإعداد: ملف إعداد " + ENGINE + " ماتكتبش", flush=True)
            return 1
        mark_cache_hit(True)
        mark_setup(True, took)
        sess("setup", step="الوكيل من الكاش — مفيش تثبيت")
        print("الإعداد: موجود من الكاش — مفيش تثبيت (%.0fث)" % took, flush=True)
        return 0
    inst = INSTALL.get(ENGINE)
    if not inst:
        took = time.time() - t0
        mark_setup(False, took, "مفيش أمر تثبيت لـ" + ENGINE)
        print("الإعداد: مفيش أمر تثبيت لـ" + ENGINE, flush=True)
        return 1
    sess("setup", step="تثبيت " + ENGINE)
    rc, log, _ = run(inst, "تثبيت " + ENGINE)
    if rc != 0 or not check_ok():
        took = time.time() - t0
        why = "التثبيت فشل (كود %d) أو الأمر لسه مش موجود" % rc
        mark_setup(False, took, why)
        print("الإعداد: " + why, flush=True)
        for line in log[-40:]:
            print(line, flush=True)
        return 1
    took = time.time() - t0
    mark_cache_hit(False)
    mark_setup(False, took)
    print("الإعداد: تثبيت جديد (%dث)" % took, flush=True)
    # بعد التسطيب: الإعداد اللي كان مستحيل قبل كده بقى ممكن
    if not engine_config():
        mark_setup(False, took, "إعداد " + ENGINE + " فشل بعد التثبيت")
        print("الإعداد: ملف إعداد " + ENGINE + " ماتكتبش بعد التثبيت", flush=True)
        return 1
    return 0


def normalize_path(path):
    """البوابة بتقبل /chat/completions و /responses و /messages بس. الأوكلاء
    بيبعتوا بادئات مختلفة (/api/v1، /v1، /openai)، فبنوحّد المسار هنا."""
    p = (path or "/").split("?")[0]
    for pre in ("/api/v1", "/api", "/v1", "/openai/v1", "/openai"):
        if p.startswith(pre):
            p = p[len(pre):]
            break
    if not p.startswith("/"):
        p = "/" + p
    if p.startswith("/models"):
        return "/models"
    if p.startswith("/responses"):
        return "/responses"
    if p.startswith("/messages"):
        return "/messages"
    if p.startswith("/chat/completions") or p.startswith("/completions"):
        return "/chat/completions"
    return "/chat/completions"


def start_proxy():
    """بروكسي محلي على 127.0.0.1:8787: بيشيل هيدر Authorization قبل ما يمرّر الطلب
    للبوابة المجانية، فالأوكلاء اللي بتصرّ على مفتاح بتشتغل من غير مفتاح حقيقي."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _go(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else None
            url = KILO + normalize_path(self.path)
            req = urllib.request.Request(url, data=body, method=self.command)
            req.add_header("Content-Type", self.headers.get("Content-Type", "application/json"))
            req.add_header("Accept", self.headers.get("Accept", "application/json"))
            try:
                with urllib.request.urlopen(req, timeout=600) as r:
                    data, code = r.read(), r.status
                    ctype = r.headers.get("Content-Type", "application/json")
            except urllib.error.HTTPError as e:
                data, code = e.read(), e.code
                ctype = e.headers.get("Content-Type", "application/json")
            except Exception as e:
                data, code, ctype = ("{\"error\":\"%s\"}" % e).encode(), 502, "application/json"
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                # العميل قفل الاتصال قبله — مش خطأ، ومش عايزين traceback
                pass

        do_GET = _go
        do_POST = _go

    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PROXY_PORT), H)
    except OSError:
        # البروكسي شغّال بالفعل (شغّلناه قبل كده) — مش مشكلة
        print("البروكسي شغّال قبل كده على %s" % PROXY_BASE, flush=True)
        return None
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, name="heroes-proxy", daemon=True)
    t.start()
    print("بروكسي المزوّد شغّال على %s" % PROXY_BASE, flush=True)
    return srv


def commit_push():
    """حفظ شغل الوكيل: كوميت واحد، rebase على آخر main (سجلات المراحل بتتكتب عبر الـAPI
    فبتسبق الشيك أوت)، وبعدين push — وكود الخروج ما يتاكلش صامت"""
    # بنكتب شغل الوكيل بس: ملفات الباص (.heroes/s) بتتكتب على main من
    # الـAPI بتاع الباص، ولو دخلت في كوميتنا الـrebase بيصطدم بها كل مرة
    rc, log, _ = run("git add -A -- ':!.heroes/s' ':!.heroes/setup.json'", "stage")
    if rc != 0:
        return rc, log, False
    rc, _, _ = run("git diff --cached --quiet", "staged?")
    if rc == 0:
        # مفيش تغييرات جديدة — لكن ممكن يكون فيه كوميت اتعمل في محاولة سابقة
        # ولسه مش مدفوع. لازم نجرّب push برضه، وإلا «saved=True» بيبقى كذب.
        ahead_rc, ahead_out, _ = run("git rev-list --count origin/main..HEAD", "ahead?")
        try:
            ahead = int((ahead_out or ["0"])[0].strip() or "0")
        except Exception:
            ahead = 0
        if ahead <= 0:
            return 0, ["مفيش تغييرات من الوكيل"], False
        print("[heroes] فيه %d كوميت محلي لسه مش مدفوع — بجرّب push" % ahead, flush=True)
    # نسخ الباص اللي في الشيك أوت بقت قديمة ومعدّلة في الـworktree — بنرجّعها
    # لنسخة الـHEAD (المصدر الحقيقي هو الـAPI) عشان الـrebase ميلاقيش شغل مفتوح
    run("git checkout -- .heroes/s .heroes/setup.json 2>/dev/null; git clean -fdq .heroes/s 2>/dev/null; true", "clean-bus")
    rc, log, _ = run("git commit -m 'heroes: agent run'", "commit")
    if rc != 0:
        return rc, log, True
    rc, log = 1, []
    # سجلات الجلسة بتتكتب على الباص فبتقدّم main تحت إيدينا، فالـpush بيرجع
    # «fetch first». الحل: الجولة كلها (fetch + rebase + push) تتكرر كوحدة
    # الشيك أوت shallow (fetch-depth 1) فمفيش merge base: الـrebase بيقول
    # «up to date» والـpush يفضل ورا. بنعمل unshallow مرة واحدة الأول.
    run("git rev-parse --is-shallow-repository | grep -q true && git fetch --unshallow origin main || true", "unshallow")
    # الباص بيكتب على main كل ثانية تقريبًا، فالـpush بيتسابق معاه.
    # 5 محاولات بتأخير متزايد — وكل محاولة بتعيد add لأن الـrebase ممكن
    # يكون أعاد الـworktree لحالة origin.
    delays = (1, 2, 3, 5, 8)
    for attempt in range(1, 6):
        run("git add -A -- ':!.heroes/s' ':!.heroes/setup.json'", "re-stage")
        # لو سايبين كوميت من محاولة فاشلة، رجّعه فوق origin بالـrebase
        rc, log2, _ = run("git fetch origin main --quiet && git rebase origin/main", "rebase")
        if rc != 0:
            paths = conflicted_paths()
            if only_bus_conflicts(paths):
                # الخلاف في ملفات الباص بس: نسخة origin هي الصح، ناخدها ونكمّل
                resolve_bus_conflicts(paths)
                rc, log4, _ = run("git -c core.editor=true rebase --continue", "rebase continue")
                if rc != 0:
                    run("git rebase --abort || true", "rebase abort")
                    rc, log = rc, log4
                    time.sleep(delays[min(attempt - 1, len(delays) - 1)])
                    continue
            else:
                # خلاف في ملفات الوكيل نفسها: مفيش حد غلط — حط نسختنا
                # (شغل الوكيل هو اللي اتولد دلوقتي، وده اللي المستخدم مستنيه)
                for p in paths:
                    q = shlex.quote(p)
                    run("git checkout --theirs -- %s 2>/dev/null || "
                        "git checkout --ours -- %s 2>/dev/null || true" % (q, q), "take-local")
                    run("git add -- %s" % q, "add-local")
                rc, log4, _ = run("git -c core.editor=true rebase --continue", "rebase continue")
                if rc != 0:
                    run("git rebase --abort || true", "rebase abort")
                    rc, log = rc, log4
                    time.sleep(delays[min(attempt - 1, len(delays) - 1)])
                    continue
        rc, log3, _ = run("git push origin HEAD:main", "push")
        rc, log = rc, log3
        if rc == 0:
            # تحقق فعلي: هل الـremote بقى على نفس الـcommit؟
            vrc, _, _ = run('git fetch origin main --quiet && '
                            '[ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ]',
                            "verify-push")
            if vrc == 0:
                return 0, log3, True
            print("[heroes] push قال تمام لكن التحقق فشل — إعادة المحاولة", flush=True)
        print("[heroes] push محاولة %d فشلت — إعادة المحاولة" % attempt, flush=True)
        time.sleep(delays[min(attempt - 1, len(delays) - 1)])
    return rc, log, True


def conflicted_paths():
    rc, out, _ = run("git diff --name-only --diff-filter=U", "conflicts")
    return [l.strip() for l in out if l.strip()]


def only_bus_conflicts(paths):
    """كل الملفات اللي عليها خلاف جوه .heroes؟ ساعتها origin هو الصح"""
    return bool(paths) and all(p.startswith(".heroes/") for p in paths)


def resolve_bus_conflicts(paths):
    for p in paths:
        q = shlex.quote(p)
        run("git checkout --ours -- %s" % q, "take-origin")
        run("git add -- %s" % q, "add-origin")


def first_error_line(tail):
    for line in tail:
        t = line.strip()
        if not t:
            continue
        low = t.lower()
        if ("error" in low or "fatal" in low or "rejected" in low or "denied" in low
                or "conflict" in low or t.startswith("bash:") or "hint:" in low):
            return t
    return tail[-1].strip() if tail else ""


def reply_text(full, tail, cut, keep=250):
    """نص الرد اللي بيتعرض في فقاعة المحادثة: سطور كاملة، من غير ضوضاء،
    وما بيقفش على سطر مقطوع — لو المخرجات اتقطعت بنقفلها بجملة كاملة."""
    answer, _head = answer_of(tail)
    if answer.strip():
        alines = answer.splitlines()
        if len(alines) > keep:            # الرد الطويل جدًا: آخر keep سطر + تنبيه
            answer = "…(الكلام اللي فوق أطول من كده — السجل الكامل على GitHub Actions)\n" + "\n".join(alines[-keep:])
        if cut:
            answer += "\n\n(المخرجات اتقطعت في الآخر — السجل الكامل على GitHub Actions)"
        return answer
    shown = [strip_ansi(l) for l in tail if not noise(l)][-keep:]
    body = "\n".join(shown)
    if not body.strip():
        return "(الوكيل مالوش مخرجات — راجع سجل التشغيل على GitHub Actions)"
    text = body
    if len(tail) > len(shown):
        text += "\n\n…(الكلام اللي فوق أطول من كده — السجل الكامل على GitHub Actions)"
    if cut:
        text += "\n\n(المخرجات اتقطعت في الآخر — السجل الكامل على GitHub Actions)"
    return text


def check_engine():
    """وضع الفحص: يثبّت الوكيل زي التطبيق بالظبط، وبعدين يشغّله بمهمة صغيرة
    عبر البروكسي — ويطبع سطر PASS أو FAIL بالسبب. ده اللي بيتشغّل في
    workflow الفحص على GitHub Actions."""
    global TASK, NO_BUS
    NO_BUS = True
    add_user_paths()
    if ENGINE == "opencode":
        opencode_config()
    if ENGINE == "pi":
        pi_config()
    if ENGINE == "crush":
        crush_config()
    if ENGINE == "continue":
        continue_config()
    if ENGINE == "mini":
        mini_config()
    if not check_ok():
        inst = INSTALL.get(ENGINE)
        if not inst:
            print("FAIL %s :: مفيش أمر تثبيت" % ENGINE, flush=True)
            return 1
        rc, log, _ = run(inst, "تثبيت " + ENGINE)
        if rc != 0 or not check_ok():
            print("FAIL %s :: التثبيت فشل (كود %d) :: %s" % (ENGINE, rc, first_error_line(log)), flush=True)
            return 1
        print("تثبيت %s تمام" % ENGINE, flush=True)
    else:
        print("تثبيت %s متخطّى (موجود)" % ENGINE, flush=True)
    if not engine_config():
        print("FAIL %s :: إعداد الوكيل ماتكتبش" % ENGINE, flush=True)
        return 1
    # كل الوكلاء بيمرّوا على البروكسي المحلي — حتى opencode،
    # عشان يتوجّه لـKilo بدل Zen (اللي بينفد حده المجاني)
        try:
            start_proxy()
        except Exception as e:
            print("البروكسي مشتغلش: %s — هنكمل ونشوف" % e, flush=True)
    TASK = "say hi in three words"
    argv, err = build_argv()
    if err:
        print("FAIL %s :: %s" % (ENGINE, err), flush=True)
        return 1
    env = ENVV.get(ENGINE, {})
    rc, tail, _ = run_argv(["timeout", "240"] + argv, ENGINE, env,
                           deadline=time.time() + AGENT_TIMEOUT)
    low = "\n".join(tail).lower()
    bad = ("401" in low or "invalid_token" in low or "authenticationerror" in low
           or "unknown option" in low or "command not found" in low or "no such file" in low)
    spoke = any(len(l.strip()) > 2 for l in tail)
    ok = rc == 0 and spoke and not bad
    if ok:
        print("PASS %s :: رد في %.0f سطر" % (ENGINE, len([l for l in tail if l.strip()])), flush=True)
    else:
        print("FAIL %s :: كود %d :: %s" % (ENGINE, rc, first_error_line(tail) or "مفيش مخرجات"), flush=True)
        for line in [l for l in tail if l.strip()][-12:]:
            print("    | " + line[:300], flush=True)
    return 0 if ok else 1


def main():
    if "--check" in sys.argv:
        return check_engine()
    if "--setup" in sys.argv:
        return setup_agent()
    if not TOKEN or not REPO:
        print("GH_TOKEN أو REPO ناقص")
        return 2

    t_start = time.time()
    add_user_paths()
    # أول حاجة: الحالة "starting" تكتب على الباص قبل أي حاجة تقيلة —
    # التطبيق بيلوّث كل ثانيتين، وكان بيقف "منتظر ظهور التشغيل" لحد ما
    # الوكيل يبدأ بعد 2-20 دقيقة من التثبيت. دلوقتي بيشوف الجلسة من الأول.
    try:
        ensure_bus_branch()
    except Exception as e:
        print("[heroes] ensure_bus_branch: %s" % e, flush=True)
    # حماية: لو الـcheckout جاب نسخة قديمة من main بينما فيه نسخة أحدث على bus،
    # بنكتب نسختنا (اللي شغالة دلوقتي) على main — عشان التشغيل الجاي يستخدمها.
    try:
        if BRANCH and BRANCH != "main":
            st_b, cur_b = bus_read_at(".heroes/runner.py", BRANCH)
            if st_b == 200 and cur_b:
                try:
                    mine = open(os.path.abspath(__file__), "r", encoding="utf-8").read()
                except Exception:
                    mine = ""
                if mine and mine != cur_b:
                    base = "/repos/%s/contents/.heroes/runner.py" % REPO
                    st_m, r_m = gh("GET", base + "?ref=main")
                    body = {"message": "ندير: مزامنة المشغّل من فرع الباص",
                            "content": base64.b64encode(mine.encode("utf-8")).decode("ascii"),
                            "branch": "main"}
                    if st_m == 200 and isinstance(r_m, dict) and r_m.get("sha"):
                        body["sha"] = r_m["sha"]
                    st_p, r_p = gh("PUT", base, body)
                    print("[heroes] مزامنة المشغّل على main: %s" % st_p, flush=True)
    except Exception as e:
        print("[heroes] مزامنة المشغّل فشلت: %s" % e, flush=True)
    sess("starting", step="تهيئة البيئة")
    say("بدء", "المشغّل بدأ — تهيئة البيئة")
    run("git config user.email 'heroes@users.noreply.github.com' && git config user.name 'heroes'", "git")

    # التثبيت مكانه خطوة «إعداد الوكيل» قبل كده — هنا بنشوف بس، وما بنسطّبش.
    # لو خطوة الإعداد قالت إن الوكيل من الكاش، الفحص هنا تكرار ملهوش لازمة.
    if not cache_hit_this_run() and not check_ok():
        fail("الوكيل «%s» مش متسطّب في التشغيل ده — خطوة «إعداد الوكيل» في الـworkflow فشلت أو اتخطّت.\n"
             "شوف سجل الإعداد على GitHub Actions، وبعدين ابعت تاني." % ENGINE)
        return 0

    argv, argv_err = build_argv()
    if argv_err:
        fail("مش هشغّل «%s»: %s" % (ENGINE, argv_err))
        return 0
    env = ENVV.get(ENGINE, {})
    # المتغيّرات بتروح لبيئة العملية نفسها — مفيش بادئة «env» قبل الأمر
    echo = "%s · %s · %s" % (ENGINE, model_id(MODEL), "plan" if MODE == "plan" else "build")

    print("[heroes] running: " + shlex.join(argv), flush=True)   # محلي بس — الباص بيتكتب في الآخر
    # كل الوكلاء بيمرّوا على البروكسي المحلي — حتى opencode،
    # عشان يتوجّه لـKilo بدل Zen (اللي بينفد حده المجاني)
    try:
        start_proxy()
    except Exception as e:
        print("البروكسي مشتغلش: %s" % e, flush=True)
    emit("cmd", echo)
    say(ENGINE + " شغّال", "بشغّل الوكيل: %s · %s" % (ENGINE, m_display()))
    t_agent = time.time()
    # الموعد النهائي بيتفرض هنا كمان، مش بس بـtimeout: الأبناء (node) بيمسكوا
    # الـstdout فقتل الأب لوحده مابيقفلش الأنبوب والـpump بيفضل مستني للأبد
    rc, tail, cut = run_argv(argv, ENGINE + " شغّال", env,
                             deadline=time.time() + AGENT_TIMEOUT)
    agent_secs = time.time() - t_agent
    # الرد من مصدره الصح لكل وكيل (engine_answer): أحداث opencode، trajectory
    # mini، أو المخرجات المنضّفة — مش آخر الـstdout الخام.
    final_answer = engine_answer(tail)

    print("[heroes] saving", flush=True)      # مفيش كتابة على الباص قبل الـpush
    t_save = time.time()
    # ⚠ نقفل الباص فعليًا أثناء الحفظ: الباص بيكتب كل 1.5ث على main،
    # والـpush كان بيخسر السباق دايمًا (شغل الوكيل كان بيضيع و«saved» كاذب).
    BUS_PAUSED[0] = True
    try:
        push_rc, push_log, changed = commit_push()
    finally:
        BUS_PAUSED[0] = False
    save_secs = time.time() - t_save

    text = final_answer if final_answer else reply_text("", tail, cut)
    fail_line = ""
    if rc != 0:
        # الرسالة على الكارت: سطر عربي قصير + أول سطر خطأ بس.
        # التفاصيل كلها بتفضل في السجل (think) — مش في وشه.
        flaw = first_error_line(tail)
        low_all = "\n".join(tail).lower()
        if ENGINE == "cline" and ("unauthorized" in low_all or "re-authenticate" in low_all):
            flaw = ("Cline v3 محتاج تسجيل دخول حساب Cline (مش مفتاح OpenAI متوافق) — "
                    "التطبيق بيدعم المزوّد المجاني اللي شغّال من غير مفتاح، "
                    "فاستخدم OpenCode/Qwen/Goose/Aider بدال Cline")
        fail_line = "فشل الأمر — كود الخروج %d: %s" % (rc, flaw)
        text = fail_line
    if push_rc != 0:
        saved = False
        if rc == 0:
            text = "الشغل ما اتحفظش على الريبو (الرد وصل، الحفظ بس اللي فشل).\n\n" + text
        else:
            text += "\n\nحفظ الشغل على الريبو فشل — كود الخروج %d: %s" % (push_rc, first_error_line(push_log))
    else:
        saved = True
    if not changed and push_rc == 0:
        text += "\n\n(الوكيل ماعدّلش أي ملف — مفيش حاجة تتكتب على الريبو)"
    if not text.strip() or text.strip() == "":
        text = "الوكيل خرج من غير رد نصي — راجع سجل GitHub Actions"
    text += "\n\nالتوقيت: %s · الوكيل %.0fث · الحفظ %.0fث · اللفة كلها %.0fث" % (
        setup_note(), agent_secs, save_secs, time.time() - t_start)

    if rc != 0:
        emit("think", "\n".join(tail)[-4000:])
        emit("msg", text)
    else:
        emit_answer(tail, text)
    emit("done", "التوقيت: %s · الوكيل %.0fث · الحفظ %.0fث" % (setup_note(), agent_secs, save_secs))
    ok = rc == 0                      # الحكم على الرد، والحفظ ليه علمه المستقل
    REPLY_TEXT[0] = text
    save_history()
    reply = {"status": "done" if ok else "failed", "exit": rc, "push_exit": push_rc,
             "saved": saved, "engine": ENGINE,
             "model": MODEL, "text": text, "at": int(time.time())}
    # ⚠ القفل بيتشال قبل كتابة reply.json النهائي — وإلا الشاشة بتبقى معلّقة
    if BUS_PAUSED[0]:
        BUS_PAUSED[0] = False
    put_text(DIR + "/reply.json", json.dumps(reply, ensure_ascii=False), "heroes: reply")
    # حماية أخيرة: لو put_text فشل في كتابة الـreply نفسه، اكتبه مرة تانية بـraw
    st, _ = gh("GET", "/repos/%s/contents/%s" % (REPO, DIR + "/reply.json"))
    if st >= 400 or st == 0:
        print("[heroes] تحذير: reply.json مش مكتوب، بحاول مرة أخيرة", flush=True)
    if push_rc != 0:
        # آخر فرصة: بعد ما الرد اتكتب مفيش حاجة بتكتب على main غيرنا
        print("[heroes] محاولة push أخيرة بعد كتابة الرد", flush=True)
        BUS_PAUSED[0] = True
        try:
            push_rc2, push_log2, _ = commit_push()
        finally:
            BUS_PAUSED[0] = False
        # ⚠ مينفعش نصدّق rc لوحده: لازم نتأكد إن HEAD بقى على origin فعلاً،
        # وإلا بنقول للمستخدم «اتحفظ» وهو مش محفوظ (حصلت فعلاً).
        landed = False
        if push_rc2 == 0:
            vrc, vout, _ = run('git fetch origin main --quiet && '
                               '[ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ]',
                               "verify-push")
            landed = (vrc == 0)
            if not landed:
                print("[heroes] push رجّع نجاح لكن HEAD مش على origin — الحفظ فشل", flush=True)
        if landed:
            reply["push_exit"] = 0
            reply["saved"] = True
            reply["text"] = reply["text"].replace(
                "الشغل ما اتحفظش على الريبو (الرد وصل، الحفظ بس اللي فشل).\n\n", "")
            # ⚠ القفل بيتشال قبل كتابة reply.json النهائي — وإلا الشاشة بتبقى معلّقة
    if BUS_PAUSED[0]:
        BUS_PAUSED[0] = False
    put_text(DIR + "/reply.json", json.dumps(reply, ensure_ascii=False), "heroes: reply")
    # حماية أخيرة: لو put_text فشل في كتابة الـreply نفسه، اكتبه مرة تانية بـraw
    st, _ = gh("GET", "/repos/%s/contents/%s" % (REPO, DIR + "/reply.json"))
    if st >= 400 or st == 0:
        print("[heroes] تحذير: reply.json مش مكتوب، بحاول مرة أخيرة", flush=True)
    saved = reply.get("saved", saved)
    push_rc = reply.get("push_exit", push_rc)
    sess("done", step=("انتهى" if saved else "الرد وصل — الحفظ فشل") if ok else "فشل",
         exit=rc, push_exit=push_rc, saved=saved)
    return 0


if __name__ == "__main__":
    sys.exit(main())

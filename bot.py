from __future__ import annotations

import asyncio, csv, enum, hashlib, html, io, json, logging, os, random, re
from datetime import datetime, timedelta, timezone
from typing import Any

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand, BufferedInputFile, CallbackQuery,
    InlineKeyboardButton, InlineKeyboardMarkup, Message,
)
from dotenv import load_dotenv
from sqlalchemy import (
    BigInteger, Boolean, DateTime, Enum as SAEnum, Float, ForeignKey,
    Index, Integer, JSON, String, Text, UniqueConstraint, event, func, select,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, selectinload

load_dotenv()
LETTERS = ("A", "B", "C", "D", "E", "F")
REVEAL_TXT = {"instant": "فوري (Instant)", "end_of_exam": "بعد الإنهاء (End of Exam)", "hidden": "مخفي (Hidden)"}

def utcnow() -> datetime: return datetime.now(timezone.utc)
def ensure_utc(dt: datetime | None) -> datetime | None:
    return None if dt is None else (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc))
def esc(v: str | None) -> str: return html.escape(v or "", quote=False)
def stem_hash(t: str) -> str: return hashlib.sha256(re.sub(r"\s+", " ", t.strip().lower()).encode()).hexdigest()
def slugify(v: str) -> str: return re.sub(r"[^a-z0-9]+", "-", v.strip().lower()).strip("-") or "general"
def fmt_t(s: int) -> str:
    s = max(0, int(s)); h, r = divmod(s, 3600); m, sec = divmod(r, 60)
    return f"{h:02d}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"
def pbar(done: int, total: int, w: int = 10) -> str:
    f = 0 if total <= 0 else max(0, min(w, round((done / total) * w)))
    return "█" * f + "░" * (w - f)
def grade(p: float) -> str:
    return "ممتاز (Excellent)" if p >= 90 else "جيد جداً (Very Good)" if p >= 80 else "جيد (Good)" if p >= 70 else "مقبول (Pass)" if p >= 60 else "يحتاج مراجعة (Needs Review)"

class Settings:
    def __init__(self) -> None:
        self.token = os.getenv("BOT_TOKEN", "").strip()
        if not self.token:
            raise ValueError("BOT_TOKEN is missing. Add it in .env or host environment variables.")
        self.admins = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
        self.db_url = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./dental_quiz.db").strip()
        self.max_import = max(1, int(os.getenv("MAX_IMPORT_QUESTIONS", "500")))
    def is_admin(self, uid: int | None) -> bool: return uid is not None and uid in self.admins

# --- Database Models ---
class Base(DeclarativeBase): pass
class RevealMode(str, enum.Enum): INSTANT = "instant"; END_OF_EXAM = "end_of_exam"; HIDDEN = "hidden"
class AttemptStatus(str, enum.Enum): IN_PROGRESS = "in_progress"; COMPLETED = "completed"; EXPIRED = "expired"
class Difficulty(str, enum.Enum): EASY = "easy"; MEDIUM = "medium"; HARD = "hard"

def _enum(cls): return SAEnum(cls, values_callable=lambda x: [e.value for e in x])

class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True, nullable=False)
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    username: Mapped[str | None] = mapped_column(String(100))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_active_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

class Subject(Base):
    __tablename__ = "subjects"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    name_ar: Mapped[str] = mapped_column(String(120), nullable=False)
    name_en: Mapped[str] = mapped_column(String(120), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

class Topic(Base):
    __tablename__ = "topics"
    __table_args__ = (UniqueConstraint("subject_id", "name_en", name="uq_topic_subj"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subject_id: Mapped[int] = mapped_column(ForeignKey("subjects.id", ondelete="CASCADE"), nullable=False)
    name_ar: Mapped[str] = mapped_column(String(150), nullable=False)
    name_en: Mapped[str] = mapped_column(String(150), nullable=False)

class Question(Base):
    __tablename__ = "questions"
    __table_args__ = (UniqueConstraint("subject_id", "stem_hash", name="uq_q_stem"), Index("ix_q_subj_act", "subject_id", "is_active"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subject_id: Mapped[int] = mapped_column(ForeignKey("subjects.id", ondelete="CASCADE"), nullable=False)
    topic_id: Mapped[int | None] = mapped_column(ForeignKey("topics.id", ondelete="SET NULL"))
    stem: Mapped[str] = mapped_column(Text, nullable=False)
    stem_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    options: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    correct_index: Mapped[int] = mapped_column(Integer, nullable=False)
    explanation: Mapped[str | None] = mapped_column(Text)
    difficulty: Mapped[Difficulty] = mapped_column(_enum(Difficulty), default=Difficulty.MEDIUM, nullable=False)
    tags: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    source_ref: Mapped[str | None] = mapped_column(String(200))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

class Exam(Base):
    __tablename__ = "exams"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(180), nullable=False)
    subject_id: Mapped[int | None] = mapped_column(ForeignKey("subjects.id", ondelete="SET NULL"))
    duration_seconds: Mapped[int] = mapped_column(Integer, default=900, nullable=False)
    question_count: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    reveal_mode: Mapped[RevealMode] = mapped_column(_enum(RevealMode), default=RevealMode.END_OF_EXAM, nullable=False)
    shuffle_questions: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    shuffle_options: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_published: Mapped[bool] = mapped_column(Boolean, default=False, index=True, nullable=False)
    is_practice: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_by: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

class ExamAttempt(Base):
    __tablename__ = "exam_attempts"
    __table_args__ = (Index("ix_att_user_st", "user_id", "status"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    exam_id: Mapped[int] = mapped_column(ForeignKey("exams.id", ondelete="CASCADE"), index=True, nullable=False)
    status: Mapped[AttemptStatus] = mapped_column(_enum(AttemptStatus), default=AttemptStatus.IN_PROGRESS, nullable=False)
    question_order: Mapped[list[int]] = mapped_column(JSON, nullable=False)
    option_orders: Mapped[dict[str, list[int]]] = mapped_column(JSON, nullable=False)
    current_index: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reveal_mode_snapshot: Mapped[RevealMode] = mapped_column(_enum(RevealMode), default=RevealMode.END_OF_EXAM, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    score: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_questions: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    percentage: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    user: Mapped["User"] = relationship()
    exam: Mapped["Exam"] = relationship()
    answers: Mapped[list["AttemptAnswer"]] = relationship(cascade="all, delete-orphan", order_by="AttemptAnswer.id")

class AttemptAnswer(Base):
    __tablename__ = "attempt_answers"
    __table_args__ = (UniqueConstraint("attempt_id", "question_id", name="uq_att_q"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    attempt_id: Mapped[int] = mapped_column(ForeignKey("exam_attempts.id", ondelete="CASCADE"), index=True, nullable=False)
    question_id: Mapped[int] = mapped_column(ForeignKey("questions.id", ondelete="CASCADE"), nullable=False)
    selected_original_index: Mapped[int] = mapped_column(Integer, nullable=False)
    selected_display_index: Mapped[int] = mapped_column(Integer, nullable=False)
    is_correct: Mapped[bool] = mapped_column(Boolean, nullable=False)

def make_db(url: str):
    kw: dict[str, Any] = {"echo": False, "future": True}
    if url.startswith("sqlite"): kw["connect_args"] = {"timeout": 30}
    eng = create_async_engine(url, **kw)
    if url.startswith("sqlite"):
        @event.listens_for(eng.sync_engine, "connect")
        def _pragmas(conn, _):
            c = conn.cursor()
            c.execute("PRAGMA foreign_keys=ON;"); c.execute("PRAGMA journal_mode=WAL;"); c.execute("PRAGMA busy_timeout=5000;")
            c.close()
    return eng, async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)

# --- Services ---
class QuizError(Exception): pass

def _correct_idx(item: dict[str, Any], n: int) -> int:
    if item.get("correct_index") is not None:
        i = item["correct_index"]
        if isinstance(i, bool) or not isinstance(i, int) or not (0 <= i < n): raise ValueError(f"bad correct_index: {i}")
        return i
    if item.get("correct_option") is not None:
        lt = str(item["correct_option"]).strip().upper()
        if lt in LETTERS and LETTERS.index(lt) < n: return LETTERS.index(lt)
        raise ValueError(f"bad correct_option: {lt}")
    raise ValueError("missing correct_index or correct_option")

async def import_json(s: AsyncSession, data: bytes, max_q: int) -> str:
    try: raw = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e: return f"⚠️ خطأ في قراءة JSON: <code>{esc(str(e))}</code>"
    def_sub: dict[str, Any] = {}
    if isinstance(raw, list): items = raw
    elif isinstance(raw, dict) and isinstance(raw.get("questions"), list):
        items = raw["questions"]
        if isinstance(raw.get("subject"), dict): def_sub = raw["subject"]
        elif isinstance(raw.get("subject"), str): def_sub = {"name_en": raw["subject"], "name_ar": raw["subject"]}
    else: return "⚠️ الصيغة يجب أن تكون قائمة [...] أو كائناً فيه <code>questions</code>."
    if len(items) > max_q: return f"⚠️ العدد ({len(items)}) يتجاوز الحد الأقصى ({max_q})."
    added = skipped = 0; errs: list[str] = []; valid_d = {d.value for d in Difficulty}
    sc: dict[str, Subject] = {}; tc: dict[tuple[int, str], Topic] = {}; hc: dict[int, set[str]] = {}
    for pos, it in enumerate(items, 1):
        if not isinstance(it, dict): errs.append(f"#{pos}: ليس كائناً"); continue
        try:
            stem = str(it.get("stem") or it.get("question") or "").strip()
            if len(stem) < 3: raise ValueError("السؤال قصير جداً")
            ro = it.get("options")
            if not isinstance(ro, list) or not (2 <= len(ro) <= 6): raise ValueError("options بين 2 و6 خيارات")
            opts = [str(o).strip() for o in ro]
            if any(not o for o in opts): raise ValueError("يوجد خيار فارغ")
            ci = _correct_idx(it, len(opts))
            s_en = str(it.get("subject_en") or it.get("subject") or def_sub.get("name_en") or "Dental General").strip()
            s_ar = str(it.get("subject_ar") or def_sub.get("name_ar") or s_en).strip()
            s_sl = str(it.get("subject_slug") or def_sub.get("slug") or slugify(s_en)).strip()
            dv = str(it.get("difficulty") or "medium").strip().lower()
            if dv not in valid_d: raise ValueError(f"صعوبة غير صالحة: {dv}")
            tags = it.get("tags") or []
            if not isinstance(tags, list): raise ValueError("tags يجب أن تكون قائمة")
            h = stem_hash(stem)
        except ValueError as e: errs.append(f"#{pos}: {esc(str(e))}"); continue
        subj = sc.get(s_sl)
        if not subj:
            subj = (await s.execute(select(Subject).where(Subject.slug == s_sl))).scalar_one_or_none()
            if not subj: subj = Subject(slug=s_sl, name_ar=s_ar, name_en=s_en); s.add(subj); await s.flush()
            sc[s_sl] = subj
        tid = None; te = it.get("topic_en") or it.get("topic")
        if te:
            te_s = str(te).strip(); ta_s = str(it.get("topic_ar") or te_s).strip()
            t = tc.get((subj.id, te_s))
            if not t:
                t = (await s.execute(select(Topic).where(Topic.subject_id == subj.id, Topic.name_en == te_s))).scalar_one_or_none()
                if not t: t = Topic(subject_id=subj.id, name_en=te_s, name_ar=ta_s); s.add(t); await s.flush()
                tc[(subj.id, te_s)] = t
            tid = t.id
        hs = hc.get(subj.id)
        if hs is None:
            hs = set((await s.execute(select(Question.stem_hash).where(Question.subject_id == subj.id))).scalars().all())
            hc[subj.id] = hs
        if h in hs: skipped += 1; continue
        s.add(Question(subject_id=subj.id, topic_id=tid, stem=stem, stem_hash=h, options=opts, correct_index=ci,
                       explanation=str(it["explanation"]).strip() if it.get("explanation") else None,
                       difficulty=Difficulty(dv), tags=[str(x).strip() for x in tags if str(x).strip()],
                       source_ref=str(it["source_ref"]).strip() if it.get("source_ref") else None))
        hs.add(h); added += 1
    await s.commit()
    out = [f"📥 <b>تقرير الاستيراد (JSON)</b>", f"• الإجمالي: <b>{len(items)}</b> | أُضيف: <b>{added}</b> | مكرر: <b>{skipped}</b> | أخطاء: <b>{len(errs)}</b>"]
    if errs: out.extend(f"⚠️ {e}" for e in errs[:8])
    return "\n".join(out)

async def upsert_user(s: AsyncSession, tg_id: int, name: str, uname: str | None, adm: bool) -> User:
    u = (await s.execute(select(User).where(User.telegram_id == tg_id))).scalar_one_or_none()
    if not u: u = User(telegram_id=tg_id, full_name=name or "Student", username=uname, is_admin=adm); s.add(u)
    else: u.full_name = name or u.full_name; u.username = uname; u.is_admin = u.is_admin or adm; u.last_active_at = utcnow()
    await s.commit(); await s.refresh(u); return u

async def subj_counts(s: AsyncSession) -> list[tuple[Subject, int]]:
    q = (select(Subject, func.count(Question.id))
         .outerjoin(Question, (Question.subject_id == Subject.id) & Question.is_active.is_(True))
         .where(Subject.is_active.is_(True)).group_by(Subject.id).order_by(Subject.name_en.asc()))
    return [(r[0], int(r[1])) for r in (await s.execute(q)).all()]

async def load_att(s: AsyncSession, aid: int) -> ExamAttempt | None:
    q = select(ExamAttempt).options(selectinload(ExamAttempt.exam), selectinload(ExamAttempt.answers)).where(ExamAttempt.id == aid)
    return (await s.execute(q)).scalar_one_or_none()

def secs_left(a: ExamAttempt) -> int:
    e = ensure_utc(a.expires_at); return max(0, int((e - utcnow()).total_seconds())) if e else 0

async def finalize_att(s: AsyncSession, aid: int, expired: bool = False) -> ExamAttempt:
    a = await load_att(s, aid)
    if not a: raise QuizError("المحاولة غير موجودة.")
    if a.status in (AttemptStatus.COMPLETED, AttemptStatus.EXPIRED): return a
    ok = sum(1 for x in a.answers if x.is_correct); tot = a.total_questions or len(a.question_order)
    a.score = ok; a.percentage = round((ok / tot) * 100.0, 2) if tot else 0.0
    a.finished_at = utcnow(); a.status = AttemptStatus.EXPIRED if expired else AttemptStatus.COMPLETED
    await s.commit(); return a

async def start_att(s: AsyncSession, u: User, eid: int) -> ExamAttempt:
    ex = await s.get(Exam, eid)
    if not ex: raise QuizError("الاختبار غير موجود.")
    stmt = select(Question).where(Question.is_active.is_(True))
    if ex.subject_id is not None: stmt = stmt.where(Question.subject_id == ex.subject_id)
    qs = list((await s.execute(stmt)).scalars().all())
    if not qs: raise QuizError("لا توجد أسئلة نشطة لهذا الاختبار.")
    if ex.shuffle_questions: random.shuffle(qs)
    sel = qs[: min(ex.question_count, len(qs))]; oo: dict[str, list[int]] = {}
    for q in sel:
        idx = list(range(len(q.options)))
        if ex.shuffle_options: random.shuffle(idx)
        oo[str(q.id)] = idx
    now = utcnow()
    a = ExamAttempt(user_id=u.id, exam_id=ex.id, question_order=[q.id for q in sel], option_orders=oo,
                    reveal_mode_snapshot=ex.reveal_mode, started_at=now,
                    expires_at=now + timedelta(seconds=ex.duration_seconds), total_questions=len(sel))
    s.add(a); await s.commit(); await s.refresh(a); return a

async def export_csv(s: AsyncSession, eid: int) -> tuple[str, bytes]:
    ex = await s.get(Exam, eid); title = ex.title if ex else f"exam_{eid}"
    stmt = (select(ExamAttempt).options(selectinload(ExamAttempt.user))
            .where(ExamAttempt.exam_id == eid, ExamAttempt.status.in_([AttemptStatus.COMPLETED, AttemptStatus.EXPIRED]))
            .order_by(ExamAttempt.percentage.desc(), ExamAttempt.finished_at.asc()))
    buf = io.StringIO(); w = csv.writer(buf)
    w.writerow(["attempt_id", "telegram_id", "full_name", "username", "status", "score", "total", "percentage", "finished_at"])
    for a in (await s.execute(stmt)).scalars().all():
        w.writerow([a.id, a.user.telegram_id, a.user.full_name, a.user.username or "", a.status.value, a.score, a.total_questions, a.percentage, a.finished_at.isoformat() if a.finished_at else ""])
    return title, buf.getvalue().encode("utf-8-sig")

# --- FSM & Keyboards ---
class ImpS(StatesGroup): file = State()
class ExS(StatesGroup): title = State(); subj = State(); count = State(); mins = State(); rev = State()

def kb(rows): return InlineKeyboardMarkup(inline_keyboard=rows)
def btn(t, d): return InlineKeyboardButton(text=t, callback_data=d)
def kb_main(adm: bool):
    r = [[btn("📝 الاختبارات المتاحة (Exams)", "m:exams")], [btn("⚡ تدريب سريع (Practice)", "m:prac")],
         [btn("📊 إحصائياتي (My Stats)", "m:stats")], [btn("ℹ️ المساعدة (Help)", "m:help")]]
    if adm: r.append([btn("🛠️ لوحة المشرف (Admin)", "a:home")])
    return kb(r)
kb_home = lambda: kb([[btn("🏠 القائمة الرئيسية", "m:home")]])
kb_adm = lambda: kb([[btn("📥 استيراد أسئلة (JSON)", "a:imp")], [btn("➕ إنشاء اختبار", "a:new")],
                     [btn("📋 إدارة الاختبارات", "a:exams")], [btn("📚 المواد والأسئلة", "a:subjs")], [btn("🏠 الرئيسية", "m:home")]])
kb_cancel = lambda: kb([[btn("❌ إلغاء", "a:home")]])
kb_res = lambda aid, rev: kb(([[btn("🔍 مراجعة الإجابات والشرح", f"rev:{aid}:0")]] if rev else []) + [[btn("🏠 الرئيسية", "m:home")]])
kb_ex_adm = lambda ex: kb([
    [btn("🔄 " + ("إخفاء" if ex.is_published else "نشر للطلاب"), f"a:pub:{ex.id}")],
    [btn(f"👁️ الكشف: {ex.reveal_mode.value}", f"a:revm:{ex.id}")],
    [btn("📤 تصدير CSV", f"a:csv:{ex.id}")], [btn("↩️ رجوع", "a:exams")],
])

# --- Router & Handlers ---
router = Router()
WELCOME = "🦷 <b>Dental First Year | Scientific Committee</b>\nمرحباً {n} في بوت الاختبارات وبنك الأسئلة.\nاختر من القائمة بالأسفل:"
HELP = "ℹ️ <b>المساعدة</b>\n• /start أو /menu: القائمة الرئيسية\n• /admin: لوحة المشرفين (للجنة العلمية)\nيُحسب الوقت على الخادم ويُحفظ تلقائياً عند الانتهاء."

async def edit(m: Message, t: str, mk=None):
    try: await m.edit_text(t, reply_markup=mk)
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower(): logging.debug("edit: %s", e)

def stop_t(tasks: dict[int, asyncio.Task], aid: int):
    t = tasks.pop(aid, None)
    if t and not t.done(): t.cancel()

def fmt_res(a: ExamAttempt, exp: bool = False) -> str:
    hd = "⏰ <b>انتهى الوقت وتم الحفظ!</b>" if exp else "🏁 <b>تم إنهاء الاختبار!</b>"
    out = [hd, "", f"📝 <b>{esc(a.exam.title)}</b>", f"✅ الصحيحة: <b>{a.score}/{a.total_questions}</b>",
           f"📈 النسبة: <b>{a.percentage:.1f}%</b>", f"🎖 <b>{grade(a.percentage)}</b>"]
    if a.reveal_mode_snapshot == RevealMode.HIDDEN: out.append("\n🔒 <i>الإجابات مخفية وفق إعدادات اللجنة.</i>")
    return "\n".join(out)

async def timer_job(bot: Bot, sf, tasks, aid: int, cid: int, mid: int, delay: int):
    try:
        await asyncio.sleep(max(1, delay))
        async with sf() as s:
            a = await load_att(s, aid)
            if not a or a.status != AttemptStatus.IN_PROGRESS: return
            a = await finalize_att(s, aid, True)
            try: await bot.edit_message_text(chat_id=cid, message_id=mid, text=fmt_res(a, True), reply_markup=kb_res(a.id, a.reveal_mode_snapshot != RevealMode.HIDDEN))
            except TelegramBadRequest: pass
    except asyncio.CancelledError: pass
    finally: tasks.pop(aid, None)

def start_t(bot: Bot, sf, tasks, aid: int, cid: int, mid: int, delay: int):
    stop_t(tasks, aid); tasks[aid] = asyncio.create_task(timer_job(bot, sf, tasks, aid, cid, mid, delay))

async def show_q(m: Message, sf, tasks, aid: int):
    async with sf() as s:
        a = await load_att(s, aid)
        if not a: return await edit(m, "المحاولة غير موجودة.", kb_home())
        if a.status != AttemptStatus.IN_PROGRESS or secs_left(a) <= 0:
            stop_t(tasks, aid); a = await finalize_att(s, aid, True)
            return await edit(m, fmt_res(a, True), kb_res(a.id, a.reveal_mode_snapshot != RevealMode.HIDDEN))
        if a.current_index >= len(a.question_order):
            stop_t(tasks, aid); a = await finalize_att(s, aid, False)
            return await edit(m, fmt_res(a, False), kb_res(a.id, a.reveal_mode_snapshot != RevealMode.HIDDEN))
        qid = a.question_order[a.current_index]; q = await s.get(Question, qid)
        if not q:
            stop_t(tasks, aid); a = await finalize_att(s, aid, False)
            return await edit(m, fmt_res(a, False), kb_res(a.id, a.reveal_mode_snapshot != RevealMode.HIDDEN))
        ord_i = a.option_orders.get(str(qid)) or list(range(len(q.options)))
        opts = [q.options[i] for i in ord_i]
        lines = [f"📝 <b>{esc(a.exam.title)}</b>",
                 f"سؤال <b>{a.current_index+1}/{a.total_questions}</b> {pbar(a.current_index, a.total_questions)} ⏱ <code>{fmt_t(secs_left(a))}</code>",
                 "", f"<b>{esc(q.stem)}</b>", ""] + [f"<b>{LETTERS[i]})</b> {esc(o)}" for i, o in enumerate(opts)]
        bs = [btn(LETTERS[i], f"ans:{a.id}:{a.current_index}:{i}") for i in range(len(opts))]
        rows = [bs[i:i+2] for i in range(0, len(bs), 2)] + [[btn("🏁 إنهاء الاختبار", f"end:{a.id}")]]
        await edit(m, "\n".join(lines), kb(rows))

@router.message(CommandStart())
@router.message(Command("menu"))
async def h_start(m: Message, state: FSMContext, sf, cfg: Settings):
    await state.clear()
    if not m.from_user: return
    adm = cfg.is_admin(m.from_user.id)
    async with sf() as s: await upsert_user(s, m.from_user.id, m.from_user.full_name, m.from_user.username, adm)
    await m.answer(WELCOME.format(n=esc(m.from_user.first_name or m.from_user.full_name)), reply_markup=kb_main(adm))

@router.message(Command("help"))
async def h_help(m: Message): await m.answer(HELP, reply_markup=kb_home())

@router.callback_query(F.data == "m:home")
async def c_home(cb: CallbackQuery, state: FSMContext, cfg: Settings):
    await state.clear()
    if cb.message: await edit(cb.message, WELCOME.format(n=esc(cb.from_user.first_name or cb.from_user.full_name)), kb_main(cfg.is_admin(cb.from_user.id)))
    await cb.answer()

@router.callback_query(F.data == "m:help")
async def c_help(cb: CallbackQuery):
    if cb.message: await edit(cb.message, HELP, kb_home())
    await cb.answer()

@router.callback_query(F.data == "m:stats")
async def c_stats(cb: CallbackQuery, sf, cfg: Settings):
    async with sf() as s:
        u = await upsert_user(s, cb.from_user.id, cb.from_user.full_name, cb.from_user.username, cfg.is_admin(cb.from_user.id))
        cnt, avg_p, max_p = (await s.execute(select(func.count(ExamAttempt.id), func.avg(ExamAttempt.percentage), func.max(ExamAttempt.percentage))
            .where(ExamAttempt.user_id == u.id, ExamAttempt.status.in_([AttemptStatus.COMPLETED, AttemptStatus.EXPIRED])))).one()
    if cb.message:
        await edit(cb.message, f"📊 <b>إحصائياتي</b>\n• المكتملة: <b>{int(cnt or 0)}</b>\n• المتوسط: <b>{round(float(avg_p or 0),1)}%</b>\n• الأعلى: <b>{round(float(max_p or 0),1)}%</b>", kb_home())
    await cb.answer()

@router.callback_query(F.data == "m:exams")
async def c_exams(cb: CallbackQuery, sf):
    async with sf() as s:
        exs = list((await s.execute(select(Exam).where(Exam.is_published.is_(True), Exam.is_practice.is_(False)).order_by(Exam.created_at.desc()))).scalars().all())
    if not exs:
        if cb.message: await edit(cb.message, "📭 لا توجد اختبارات منشورة حالياً.", kb_home())
        return await cb.answer()
    rows = [[btn(f"📝 {e.title} ({e.question_count} س • {max(1,round(e.duration_seconds/60))} د)", f"ei:{e.id}")] for e in exs] + [[btn("🏠 الرئيسية", "m:home")]]
    if cb.message: await edit(cb.message, "📝 <b>الاختبارات المتاحة:</b>", kb(rows))
    await cb.answer()

@router.callback_query(F.data.startswith("ei:"))
async def c_einfo(cb: CallbackQuery, sf):
    eid = int(cb.data.split(":")[1])
    async with sf() as s: ex = await s.get(Exam, eid)
    if not ex or not ex.is_published: return await cb.answer("غير متاح.", show_alert=True)
    txt = f"📝 <b>{esc(ex.title)}</b>\n• الأسئلة: <b>{ex.question_count}</b>\n• المدة: <b>{max(1,round(ex.duration_seconds/60))} د</b>\n• الكشف: <b>{REVEAL_TXT[ex.reveal_mode.value]}</b>"
    if cb.message: await edit(cb.message, txt, kb([[btn("🚀 ابدأ الآن", f"es:{eid}")], [btn("↩️ رجوع", "m:exams")]]))
    await cb.answer()

@router.callback_query(F.data.startswith("es:"))
async def c_estart(cb: CallbackQuery, bot: Bot, sf, tasks, cfg: Settings):
    eid = int(cb.data.split(":")[1])
    async with sf() as s:
        u = await upsert_user(s, cb.from_user.id, cb.from_user.full_name, cb.from_user.username, cfg.is_admin(cb.from_user.id))
        try: a = await start_att(s, u, eid)
        except QuizError as e: return await cb.answer(str(e), show_alert=True)
        delay = secs_left(a)
    if cb.message:
        await show_q(cb.message, sf, tasks, a.id)
        start_t(bot, sf, tasks, a.id, cb.message.chat.id, cb.message.message_id, delay)
    await cb.answer()

@router.callback_query(F.data == "m:prac")
async def c_prac(cb: CallbackQuery, sf):
    async with sf() as s: items = [(sub, c) for sub, c in await subj_counts(s) if c > 0]
    if not items:
        if cb.message: await edit(cb.message, "📭 بنك الأسئلة فارغ. ارفع JSON عبر <b>/admin</b>.", kb_home())
        return await cb.answer()
    rows = [[btn(f"{sub.name_ar} | {sub.name_en} ({c})", f"ps:{sub.id}")] for sub, c in items] + [[btn("🏠 الرئيسية", "m:home")]]
    if cb.message: await edit(cb.message, "⚡ <b>تدريب سريع — اختر المادة:</b>", kb(rows))
    await cb.answer()

@router.callback_query(F.data.startswith("ps:"))
async def c_psub(cb: CallbackQuery, sf):
    sid = int(cb.data.split(":")[1])
    async with sf() as s: m = next(((sub, c) for sub, c in await subj_counts(s) if sub.id == sid), None)
    if not m or m[1] == 0: return await cb.answer("لا توجد أسئلة.", show_alert=True)
    sub, cnt = m; ch = [c for c in (5, 10, 15, 20) if c <= cnt] or [cnt]
    bs = [btn(f"{c} أسئلة", f"pg:{sid}:{c}") for c in ch]
    rows = [bs[i:i+2] for i in range(0, len(bs), 2)] + [[btn("↩️ رجوع", "m:prac")]]
    if cb.message: await edit(cb.message, f"📚 <b>{esc(sub.name_ar)} | {esc(sub.name_en)}</b> ({cnt} سؤال)", kb(rows))
    await cb.answer()

@router.callback_query(F.data.startswith("pg:"))
async def c_pgo(cb: CallbackQuery, bot: Bot, sf, tasks, cfg: Settings):
    _, sid_s, cnt_s = cb.data.split(":"); sid, qc = int(sid_s), int(cnt_s)
    async with sf() as s:
        sub = await s.get(Subject, sid)
        if not sub: return await cb.answer("غير موجودة.", show_alert=True)
        ex = Exam(title=f"تدريب: {sub.name_en}", subject_id=sid, duration_seconds=max(60, qc*60), question_count=qc, reveal_mode=RevealMode.INSTANT, is_practice=True)
        s.add(ex); await s.commit(); await s.refresh(ex)
        u = await upsert_user(s, cb.from_user.id, cb.from_user.full_name, cb.from_user.username, cfg.is_admin(cb.from_user.id))
        a = await start_att(s, u, ex.id); delay = secs_left(a)
    if cb.message:
        await show_q(cb.message, sf, tasks, a.id)
        start_t(bot, sf, tasks, a.id, cb.message.chat.id, cb.message.message_id, delay)
    await cb.answer()

@router.callback_query(F.data.startswith("ans:"))
async def c_ans(cb: CallbackQuery, sf, tasks):
    _, aid_s, qi_s, oi_s = cb.data.split(":"); aid, qi, oi = int(aid_s), int(qi_s), int(oi_s)
    async with sf() as s:
        a = await load_att(s, aid)
        if not a: return await cb.answer("المحاولة غير موجودة.", show_alert=True)
        if a.status != AttemptStatus.IN_PROGRESS or secs_left(a) <= 0:
            stop_t(tasks, aid); a = await finalize_att(s, aid, True)
            if cb.message: await edit(cb.message, fmt_res(a, True), kb_res(a.id, a.reveal_mode_snapshot != RevealMode.HIDDEN))
            return await cb.answer("انتهى الوقت!")
        if not (0 <= qi < len(a.question_order)): return await cb.answer("خطأ.", show_alert=True)
        qid = a.question_order[qi]
        if any(x.question_id == qid for x in a.answers): return await cb.answer("سُجلت إجابتك مسبقاً.")
        q = await s.get(Question, qid)
        if not q: return await cb.answer("السؤال محذوف.", show_alert=True)
        ord_i = a.option_orders.get(str(qid)) or list(range(len(q.options)))
        if not (0 <= oi < len(ord_i)): return await cb.answer("خطأ.", show_alert=True)
        orig = ord_i[oi]; ok = (orig == q.correct_index)
        s.add(AttemptAnswer(attempt_id=aid, question_id=qid, selected_original_index=orig, selected_display_index=oi, is_correct=ok))
        a.current_index = max(a.current_index, qi + 1)
        last = (qi + 1 >= len(a.question_order)); rev = a.reveal_mode_snapshot
        cd = ord_i.index(q.correct_index); ctxt, stem, exp = q.options[q.correct_index], q.stem, q.explanation
        try: await s.commit()
        except IntegrityError:
            await s.rollback(); return await cb.answer("سُجلت إجابتك مسبقاً.")
    if rev == RevealMode.INSTANT:
        txt = ("✅ <b>صحيح!</b>" if ok else "❌ <b>خطأ!</b>") + f"\n\n<b>{esc(stem)}</b>\n• اختيارك: <b>{LETTERS[oi]}</b>\n• الصحيحة: <b>{LETTERS[cd]}) {esc(ctxt)}</b>"
        if exp: txt += f"\n\n💡 {esc(exp[:1200])}"
        nb = btn("📊 النتيجة" if last else "➡️ التالي", f"{'end' if last else 'nxt'}:{aid}")
        if cb.message: await edit(cb.message, txt, kb([[nb]]))
        return await cb.answer("صحيح!" if ok else "خطأ!")
    await cb.answer("تم الحفظ ✅")
    if last:
        stop_t(tasks, aid)
        async with sf() as s: a = await finalize_att(s, aid, False)
        if cb.message: await edit(cb.message, fmt_res(a, False), kb_res(a.id, a.reveal_mode_snapshot != RevealMode.HIDDEN))
    elif cb.message: await show_q(cb.message, sf, tasks, aid)

@router.callback_query(F.data.startswith("nxt:"))
async def c_nxt(cb: CallbackQuery, sf, tasks):
    if cb.message: await show_q(cb.message, sf, tasks, int(cb.data.split(":")[1]))
    await cb.answer()

@router.callback_query(F.data.startswith("end:"))
async def c_end(cb: CallbackQuery, sf, tasks):
    aid = int(cb.data.split(":")[1]); stop_t(tasks, aid)
    async with sf() as s: a = await finalize_att(s, aid, False)
    if cb.message: await edit(cb.message, fmt_res(a, False), kb_res(a.id, a.reveal_mode_snapshot != RevealMode.HIDDEN))
    await cb.answer()

@router.callback_query(F.data.startswith("rev:"))
async def c_rev(cb: CallbackQuery, sf):
    _, aid_s, pg_s = cb.data.split(":"); aid, pg = int(aid_s), int(pg_s)
    async with sf() as s:
        a = await load_att(s, aid)
        if not a or a.reveal_mode_snapshot == RevealMode.HIDDEN: return await cb.answer("المراجعة مغلقة.", show_alert=True)
        qm = {q.id: q for q in (await s.execute(select(Question).where(Question.id.in_(a.question_order)))).scalars().all()}
    am = {x.question_id: x for x in a.answers}; tot = len(a.question_order)
    if not tot: return await cb.answer()
    pg = max(0, min(pg, tot - 1)); qid = a.question_order[pg]; q = qm.get(qid)
    if not q: return await cb.answer("السؤال محذوف.", show_alert=True)
    ord_i = a.option_orders.get(str(qid)) or list(range(len(q.options)))
    cd = ord_i.index(q.correct_index); x = am.get(qid)
    st = "⚪ لم يُجب" if not x else ("✅ صحيحة" if x.is_correct else "❌ خاطئة")
    txt = f"🔍 <b>مراجعة ({pg+1}/{tot})</b> — {st}\n\n<b>{esc(q.stem)}</b>\n• اختيارك: <b>{'—' if not x else LETTERS[x.selected_display_index]}</b>\n• الصحيحة: <b>{LETTERS[cd]}) {esc(q.options[q.correct_index])}</b>"
    if q.explanation: txt += f"\n\n💡 {esc(q.explanation[:1200])}"
    nav = ([btn("⬅️ السابق", f"rev:{aid}:{pg-1}")] if pg > 0 else []) + ([btn("التالي ➡️", f"rev:{aid}:{pg+1}")] if pg + 1 < tot else [])
    if cb.message: await edit(cb.message, txt, kb(([nav] if nav else []) + [[btn("🏠 الرئيسية", "m:home")]]))
    await cb.answer()

# --- Admin Handlers ---
async def show_adm(m: Message, sf, is_edit: bool = True):
    async with sf() as s:
        uc = int((await s.execute(select(func.count(User.id)))).scalar() or 0)
        sc = int((await s.execute(select(func.count(Subject.id)))).scalar() or 0)
        qc = int((await s.execute(select(func.count(Question.id)).where(Question.is_active.is_(True)))).scalar() or 0)
        ec = int((await s.execute(select(func.count(Exam.id)).where(Exam.is_practice.is_(False)))).scalar() or 0)
    t = f"🛠️ <b>لوحة المشرف (Admin Panel)</b>\n• الطلاب: <b>{uc}</b> | المواد: <b>{sc}</b>\n• الأسئلة: <b>{qc}</b> | الاختبارات: <b>{ec}</b>"
    await (edit(m, t, kb_adm()) if is_edit else m.answer(t, reply_markup=kb_adm()))

@router.message(Command("admin"))
async def h_adm(m: Message, state: FSMContext, sf, cfg: Settings):
    if not cfg.is_admin(m.from_user.id if m.from_user else None): return await m.answer("⛔ للمشرفين فقط.")
    await state.clear(); await show_adm(m, sf, False)

@router.callback_query(F.data == "a:home")
async def c_ahome(cb: CallbackQuery, state: FSMContext, sf, cfg: Settings):
    if not cfg.is_admin(cb.from_user.id): return await cb.answer("⛔ للمشرفين فقط.", show_alert=True)
    await state.clear()
    if cb.message: await show_adm(cb.message, sf, True)
    await cb.answer()

@router.callback_query(F.data == "a:imp")
async def c_aimp(cb: CallbackQuery, state: FSMContext, cfg: Settings):
    if not cfg.is_admin(cb.from_user.id): return await cb.answer("⛔ للمشرفين فقط.", show_alert=True)
    await state.set_state(ImpS.file)
    if cb.message: await edit(cb.message, "📥 أرسل ملف الأسئلة بصيغة <code>.json</code> (UTF-8) كمستند.", kb_cancel())
    await cb.answer()

@router.message(ImpS.file, F.document)
async def h_imp(m: Message, bot: Bot, state: FSMContext, sf, cfg: Settings):
    if not cfg.is_admin(m.from_user.id if m.from_user else None): return
    doc = m.document
    if not doc or not (doc.file_name or "").lower().endswith(".json"):
        return await m.answer("⚠️ أرسل ملف <code>.json</code> فقط.", reply_markup=kb_cancel())
    buf = io.BytesIO(); f = await bot.get_file(doc.file_id)
    if not f.file_path: return await m.answer("⚠️ تعذر تنزيل الملف.", reply_markup=kb_cancel())
    await bot.download_file(f.file_path, destination=buf)
    async with sf() as s: rep = await import_json(s, buf.getvalue(), cfg.max_import)
    await state.clear(); await m.answer(rep, reply_markup=kb_adm())

@router.callback_query(F.data == "a:subjs")
async def c_asubjs(cb: CallbackQuery, sf, cfg: Settings):
    if not cfg.is_admin(cb.from_user.id): return await cb.answer("⛔ للمشرفين فقط.", show_alert=True)
    async with sf() as s: subs = await subj_counts(s)
    t = "📚 لا توجد مواد بعد." if not subs else "📚 <b>المواد:</b>\n" + "\n".join(f"• {esc(x.name_ar)} | {esc(x.name_en)}: <b>{c}</b>" for x, c in subs)
    if cb.message: await edit(cb.message, t, kb_adm())
    await cb.answer()

@router.callback_query(F.data == "a:new")
async def c_anew(cb: CallbackQuery, state: FSMContext, cfg: Settings):
    if not cfg.is_admin(cb.from_user.id): return await cb.answer("⛔ للمشرفين فقط.", show_alert=True)
    await state.set_state(ExS.title)
    if cb.message: await edit(cb.message, "➕ <b>(1/5)</b> أرسل عنوان الاختبار:", kb_cancel())
    await cb.answer()

@router.message(ExS.title)
async def h_et(m: Message, state: FSMContext, sf, cfg: Settings):
    if not cfg.is_admin(m.from_user.id if m.from_user else None): return
    title = (m.text or "").strip()
    if len(title) < 3: return await m.answer("⚠️ أدخل 3 أحرف على الأقل.", reply_markup=kb_cancel())
    await state.update_data(title=title)
    async with sf() as s: subs = await subj_counts(s)
    rows = [[btn("🌐 كل المواد", "ac:0")]] + [[btn(f"{x.name_en} ({c})", f"ac:{x.id}")] for x, c in subs] + [[btn("❌ إلغاء", "a:home")]]
    await state.set_state(ExS.subj); await m.answer("➕ <b>(2/5)</b> اختر المادة:", reply_markup=kb(rows))

@router.callback_query(ExS.subj, F.data.startswith("ac:"))
async def c_es(cb: CallbackQuery, state: FSMContext, cfg: Settings):
    if not cfg.is_admin(cb.from_user.id): return await cb.answer("⛔", show_alert=True)
    sid = int(cb.data.split(":")[1]); await state.update_data(subject_id=sid if sid > 0 else None)
    await state.set_state(ExS.count)
    if cb.message: await edit(cb.message, "➕ <b>(3/5)</b> عدد الأسئلة (1-200):", kb_cancel())
    await cb.answer()

@router.message(ExS.count)
async def h_ec(m: Message, state: FSMContext, cfg: Settings):
    if not cfg.is_admin(m.from_user.id if m.from_user else None): return
    r = (m.text or "").strip()
    if not r.isdigit() or not (1 <= int(r) <= 200): return await m.answer("⚠️ رقم بين 1 و200.", reply_markup=kb_cancel())
    await state.update_data(count=int(r)); await state.set_state(ExS.mins)
    await m.answer("➕ <b>(4/5)</b> المدة بالدقائق (1-300):", reply_markup=kb_cancel())

@router.message(ExS.mins)
async def h_em(m: Message, state: FSMContext, cfg: Settings):
    if not cfg.is_admin(m.from_user.id if m.from_user else None): return
    r = (m.text or "").strip()
    if not r.isdigit() or not (1 <= int(r) <= 300): return await m.answer("⚠️ رقم بين 1 و300.", reply_markup=kb_cancel())
    await state.update_data(mins=int(r)); await state.set_state(ExS.rev)
    await m.answer("➕ <b>(5/5)</b> نمط كشف الإجابة:", reply_markup=kb([
        [btn("⚡ فوري (Instant)", "ar:instant")], [btn("📋 بعد الإنهاء", "ar:end_of_exam")], [btn("🔒 مخفي", "ar:hidden")]]))

@router.callback_query(ExS.rev, F.data.startswith("ar:"))
async def c_er(cb: CallbackQuery, state: FSMContext, sf, cfg: Settings):
    if not cfg.is_admin(cb.from_user.id): return await cb.answer("⛔", show_alert=True)
    d = await state.get_data(); await state.clear()
    async with sf() as s:
        ex = Exam(title=d["title"], subject_id=d.get("subject_id"), question_count=d["count"],
                  duration_seconds=d["mins"]*60, reveal_mode=RevealMode(cb.data.split(":")[1]), created_by=cb.from_user.id)
        s.add(ex); await s.commit(); await s.refresh(ex)
    if cb.message: await edit(cb.message, f"📋 <b>{esc(ex.title)}</b>\nالحالة: ⚪ مسودة — اضغط نشر.", kb_ex_adm(ex))
    await cb.answer("تم الإنشاء!")

@router.callback_query(F.data == "a:exams")
async def c_aex(cb: CallbackQuery, sf, cfg: Settings):
    if not cfg.is_admin(cb.from_user.id): return await cb.answer("⛔", show_alert=True)
    async with sf() as s: exs = list((await s.execute(select(Exam).where(Exam.is_practice.is_(False)).order_by(Exam.created_at.desc()))).scalars().all())
    if not exs:
        if cb.message: await edit(cb.message, "📋 لا توجد اختبارات.", kb_adm())
        return await cb.answer()
    rows = [[btn(f"{'🟢' if e.is_published else '⚪'} {e.title}", f"a:ex:{e.id}")] for e in exs] + [[btn("↩️ رجوع", "a:home")]]
    if cb.message: await edit(cb.message, "📋 <b>إدارة الاختبارات:</b>", kb(rows))
    await cb.answer()

@router.callback_query(F.data.startswith("a:ex:"))
async def c_aexd(cb: CallbackQuery, sf, cfg: Settings):
    if not cfg.is_admin(cb.from_user.id): return await cb.answer("⛔", show_alert=True)
    async with sf() as s: ex = await s.get(Exam, int(cb.data.split(":")[2]))
    if not ex: return await cb.answer("غير موجود.", show_alert=True)
    t = f"📋 <b>{esc(ex.title)}</b>\n{'🟢 منشور' if ex.is_published else '⚪ مسودة'} | {ex.question_count} س | {max(1,round(ex.duration_seconds/60))} د\nالكشف: <b>{REVEAL_TXT[ex.reveal_mode.value]}</b>"
    if cb.message: await edit(cb.message, t, kb_ex_adm(ex))
    await cb.answer()

@router.callback_query(F.data.startswith("a:pub:"))
async def c_apub(cb: CallbackQuery, sf, cfg: Settings):
    if not cfg.is_admin(cb.from_user.id): return await cb.answer("⛔", show_alert=True)
    async with sf() as s:
        ex = await s.get(Exam, int(cb.data.split(":")[2]))
        if not ex: return await cb.answer("غير موجود.", show_alert=True)
        ex.is_published = not ex.is_published; await s.commit(); await s.refresh(ex)
    if cb.message: await edit(cb.message, f"📋 <b>{esc(ex.title)}</b>\n{'🟢 منشور' if ex.is_published else '⚪ مسودة'}", kb_ex_adm(ex))
    await cb.answer("تم التحديث.")

@router.callback_query(F.data.startswith("a:revm:"))
async def c_arevm(cb: CallbackQuery, cfg: Settings):
    if not cfg.is_admin(cb.from_user.id): return await cb.answer("⛔", show_alert=True)
    eid = int(cb.data.split(":")[2])
    if cb.message:
        await edit(cb.message, "👁️ اختر نمط الكشف:", kb([
            [btn("⚡ Instant", f"a:sr:{eid}:instant")], [btn("📋 End of Exam", f"a:sr:{eid}:end_of_exam")],
            [btn("🔒 Hidden", f"a:sr:{eid}:hidden")], [btn("↩️ رجوع", f"a:ex:{eid}")]]))
    await cb.answer()

@router.callback_query(F.data.startswith("a:sr:"))
async def c_asr(cb: CallbackQuery, sf, cfg: Settings):
    if not cfg.is_admin(cb.from_user.id): return await cb.answer("⛔", show_alert=True)
    _, _, eid_s, mode = cb.data.split(":")
    async with sf() as s:
        ex = await s.get(Exam, int(eid_s))
        if not ex: return await cb.answer("غير موجود.", show_alert=True)
        ex.reveal_mode = RevealMode(mode); await s.commit(); await s.refresh(ex)
    if cb.message: await edit(cb.message, f"📋 <b>{esc(ex.title)}</b>\nالكشف: <b>{REVEAL_TXT[ex.reveal_mode.value]}</b>", kb_ex_adm(ex))
    await cb.answer("تم التحديث.")

@router.callback_query(F.data.startswith("a:csv:"))
async def c_acsv(cb: CallbackQuery, sf, cfg: Settings):
    if not cfg.is_admin(cb.from_user.id): return await cb.answer("⛔", show_alert=True)
    eid = int(cb.data.split(":")[2])
    async with sf() as s: title, data = await export_csv(s, eid)
    if cb.message: await cb.message.answer_document(BufferedInputFile(data, filename=f"exam_{eid}_results.csv"), caption=f"📤 نتائج: <b>{esc(title)}</b>")
    await cb.answer("تم التصدير.")

async def main() -> None:
    cfg = Settings()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    eng, sf = make_db(cfg.db_url)
    async with eng.begin() as conn: await conn.run_sync(Base.metadata.create_all)
    bot = Bot(token=cfg.token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage()); tasks: dict[int, asyncio.Task] = {}
    dp["cfg"] = cfg; dp["sf"] = sf; dp["tasks"] = tasks
    dp.include_router(router)
    await bot.set_my_commands([BotCommand(command="start", description="بدء البوت"), BotCommand(command="menu", description="القائمة"),
                               BotCommand(command="help", description="المساعدة"), BotCommand(command="admin", description="المشرف")])
    await bot.delete_webhook(drop_pending_updates=True)
    logging.info("Dental First Year | Scientific Committee bot started.")
    try: await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        for t in list(tasks.values()): t.cancel()
        if tasks: await asyncio.gather(*tasks.values(), return_exceptions=True)
        await eng.dispose(); await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())

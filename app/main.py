import os
import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session, joinedload
from starlette.middleware.sessions import SessionMiddleware

from app.db.session import get_db
from app.models.agent import Agent
from app.models.agent_contract import AgentContract
from app.models.audit_log import AuditLog
from app.models.buyer_company import BuyerCompany
from app.models.currency import Currency
from app.models.division import Division
from app.models.document import RequestDocument, RequestDocumentRequirement
from app.models.report import Report
from app.models.document_type import DocumentType
from app.models.enums import AuditActionType, PaymentMethod, PaymentTermsDecision, RequestStatus, RequestType, UserRole
from app.models.payment_terms_proposal import PaymentTermsProposal
from app.models.payment_execution import PaymentExecution
from app.models.request import ConsultationRequest, PaymentRequest, PurchaseRequest, Request as RequestModel
from app.models.comment import RequestComment
from app.models.delegation import Delegation
from app.models.user import User
from app.security import flash, get_current_user, pop_flash
from app.services import status_machine, import_refs, reference_admin as refs, agent_analytics, auth
from app.services.import_refs import ImportError_
from app.services.documents import available_document_types, document_category_for_request, missing_required_documents
from app.services.exchange_rate import get_rate_for_today
from app.services.roles import is_acting_rukovoditel
from app.services.reports import (
    generate_report,
    generate_report_list,
    request_counts_report,
    payment_sums_report,
    overdue_requests_report,
    sla_report,
    clarification_report,
    request_history_report,
)


class ReportRequestPayload(BaseModel):
    """Тело POST /api/reports/requests."""

    request_id: int
    format: str = "csv"
    user_id: int | None = None  # игнорируется: авторизация из сессии


class ReportListPayload(BaseModel):
    """Тело POST /api/reports/list — экспорт всего видимого списка заявок."""

    format: str = "csv"
    # Опциональные фильтры (как в списке на странице)
    request_type: str | None = None
    status: str | None = None
    division_id: int | None = None
    user_id: int | None = None  # игнорируется: авторизация из сессии

def _rub_amount(amount: str | Decimal, rate: Decimal | None) -> Decimal | None:
    """Decimal-умножение с округлением до копеек — float здесь недопустим
    (см. аудит ChatGPT: бинарная арифметика float даёт неточности на суммах)."""
    if rate is None:
        return None
    return (Decimal(amount) * Decimal(rate)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _audit_field_change(
    db: Session, req: RequestModel, user: User, field_name: str, old_value, new_value
) -> None:
    """Запись изменения поля заявки в аудит (BR-071: 'изменение заявки').
    Пустые/неизменённые значения не логируем."""
    old_s = "" if old_value is None else str(old_value)
    new_s = "" if new_value is None else str(new_value)
    if old_s == new_s:
        return
    db.add(
        AuditLog(
            entity_type="request",
            entity_id=req.id,
            user_id=user.id,
            action_type=AuditActionType.FIELD_CHANGE,
            field_name=field_name,
            old_value=old_s or None,
            new_value=new_s or None,
        )
    )


def _audit_request_deletion(db: Session, req: RequestModel, user: User) -> None:
    """Запись в аудит ДО удаления заявки (BR-018). У audit_log нет FK на requests
    (намеренно — append-only журнал переживает удаление сущности), поэтому после
    удаления восстановить контекст по entity_id через join уже нельзя: здесь же
    дублируем номер/тип/статус/автора/заказчика текстом, чтобы запись аудита
    осталась самодостаточной и понятной даже после того, как заявки больше нет."""
    summary = (
        f"number={req.number}; type={req.type.value}; status={req.status.value}; "
        f"title={req.title}; "
        f"created_by={req.created_by.full_name if req.created_by else req.created_by_id}; "
        f"requester={req.requester.full_name if req.requester else req.requester_id}"
    )
    db.add(AuditLog(
        entity_type="request",
        entity_id=req.id,
        user_id=user.id,
        action_type=AuditActionType.REQUEST_DELETED,
        old_value=summary,
        new_value=None,
    ))


def _delete_request_files(req: RequestModel) -> None:
    """Удалить физические файлы заявки с диска перед удалением строк БД.
    Каскад ORM (cascade="all, delete-orphan") удалит сами записи RequestDocument,
    но не трогает файловую систему — без этого при массовом удалении заявок
    накапливались бы файлы-сироты в /mnt (или настроенном storage-пути)."""
    for doc in req.documents:
        if doc.storage_path and os.path.exists(doc.storage_path):
            try:
                os.remove(doc.storage_path)
            except OSError:
                pass  # не блокируем удаление заявки из-за проблемы с файлом


APP_DIR = os.path.dirname(__file__)
UPLOAD_DIR = os.getenv("UPLOAD_DIR", "/app/uploads")

# Лимиты из заявки на платежи.md / заявки консультации.md: "лимит на 1 файл - 50 Мб,
# лимит на все файлы - 500 Мб. Максимальное количество файлов - 50"
MAX_FILE_SIZE = 50 * 1024 * 1024
MAX_TOTAL_SIZE = 500 * 1024 * 1024
MAX_FILES = 50
UPLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MB

ALLOWED_FILE_EXTENSIONS = {
    ".pdf",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".csv",
    ".jpg",
    ".jpeg",
    ".png",
}

ALLOWED_CONTENT_TYPES = {
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "text/csv",
    "image/jpeg",
    "image/png",
}

# Реальная сигнатура файла (через libmagic), сверяемая с заявленным расширением.
# Клиентский Content-Type ничего не гарантирует — здесь проверяются байты файла.
# Для .doc/.xls (старые бинарные форматы Office, OLE Compound File) сигнатура
# определяется как application/x-ole-storage — именно её и требуем, а не
# application/octet-stream, чтобы проверка не превращалась в пропуск всего подряд.
_EXTENSION_TO_ACTUAL_MIMES = {
    ".pdf": {"application/pdf"},
    ".doc": {"application/x-ole-storage", "application/x-cfb"},
    ".docx": {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/zip",
    },
    ".xls": {"application/x-ole-storage", "application/x-cfb"},
    ".xlsx": {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/zip",
    },
    ".csv": {"text/csv", "text/plain", "application/csv"},
    ".jpg": {"image/jpeg"},
    ".jpeg": {"image/jpeg"},
    ".png": {"image/png"},
}


def _validate_uploaded_file(file: UploadFile) -> tuple[bool, str | None]:
    """Проверяет расширение и заявленный (клиентский) MIME-тип файла.

    Это только первый, дешёвый фильтр. Настоящая проверка содержимого —
    в _is_actual_mime_allowed, которая сверяет реальную сигнатуру файла.
    """
    if not file.filename:
        return False, "Файл не выбран."

    extension = Path(file.filename).suffix.lower()
    if extension not in ALLOWED_FILE_EXTENSIONS:
        return False, "Недопустимый тип файла. Разрешены: " + ", ".join(sorted(ALLOWED_FILE_EXTENSIONS))

    if file.content_type and file.content_type not in ALLOWED_CONTENT_TYPES:
        return False, "Недопустимый MIME-тип файла."

    return True, None


def _stored_filename(original_filename: str) -> str:
    """Имя файла на диске полностью генерируется сервером — оригинальное
    имя пользователя туда никогда не попадает (защита от спецсимволов и
    path traversal). Оригинальное имя сохраняется отдельно, в БД."""
    extension = Path(original_filename).suffix.lower()
    return f"{uuid.uuid4().hex}{extension}"


def _is_actual_mime_allowed(file_path: str, extension: str) -> bool:
    """Сверяет реальную сигнатуру файла (libmagic) с заявленным расширением."""
    import magic

    actual_mime = magic.from_file(file_path, mime=True)
    return actual_mime in _EXTENSION_TO_ACTUAL_MIMES.get(extension, set())


async def _save_upload_with_limit(file: UploadFile, dest_path: str, max_size: int) -> int:
    """Стримит файл на диск чанками, не читая его целиком в память.
    Если размер превышает max_size — обрывает запись и удаляет частичный файл.
    Возвращает фактический сохранённый размер."""
    total_size = 0
    try:
        with open(dest_path, "wb") as output:
            while True:
                chunk = await file.read(UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                total_size += len(chunk)
                if total_size > max_size:
                    raise ValueError("FILE_TOO_LARGE")
                output.write(chunk)
    except Exception:
        try:
            os.remove(dest_path)
        except FileNotFoundError:
            pass
        raise
    return total_size


def _get_session_secret() -> str:
    secret = os.getenv("SESSION_SECRET")
    if secret:
        return secret
    if os.getenv("ENVIRONMENT", "development") == "development":
        return "dev-secret-change-me"
    raise RuntimeError(
        "SESSION_SECRET не задан. В production обязательна случайная строка "
        "(например, `openssl rand -hex 32`), небезопасный дефолт использовать нельзя."
    )


def _background_rate_updater() -> None:
    """Фоновая дозагрузка курсов ЦБ (см. заявки на платежи.md, 'Edge case: cbr.ru недоступен').
    Раз в час пробуем обновить сегодняшний курс для всех активных валют; при успехе —
    значение и is_stale обновляются в кэше (кэш уже наполнен основным вызовом)."""
    import time

    from app.db.session import SessionLocal
    from app.services.exchange_rate import get_rate_for_today

    while True:
        try:
            db = SessionLocal()
            try:
                currencies = db.query(Currency).all()
                for c in currencies:
                    get_rate_for_today(db, c)  # обновит кэш, если cbr.ru доступен
                db.commit()
            finally:
                db.close()
        except Exception:
            pass  # не роняем воркер из-за единичного сбоя
        time.sleep(3600)


@asynccontextmanager
async def lifespan(_: FastAPI):
    task = asyncio.create_task(asyncio.to_thread(_background_rate_updater))
    yield
    task.cancel()


app = FastAPI(title="PayTracker MVP", lifespan=lifespan)
# https_only=True в production: без него сессионная кука уходит и по обычному
# http, что при внешнем доступе (не только локальная сеть) недопустимо —
# кука тогда может утечь по открытому Wi-Fi/прокси, даже если сам сайт на HTTPS.
# same_site="lax" (не "strict"): "strict" ломает переход по ссылке на PayTracker
# из внешнего письма/мессенджера на первый заход (кука не отправится) — "lax"
# всё ещё не даёт куке уйти с чужого сайта через автоматическую форму (CSRF),
# но пропускает обычный переход по ссылке.
app.add_middleware(
    SessionMiddleware,
    secret_key=_get_session_secret(),
    https_only=os.getenv("ENVIRONMENT", "development") == "production",
    same_site="lax",
    max_age=8 * 60 * 60,  # 8 часов — автоматический разлогин по истечении сессии
)
app.mount("/static", StaticFiles(directory=os.path.join(APP_DIR, "static")), name="static")
# Найдено при разборе безопасности: раньше тут стоял app.mount("/uploads", ...) —
# голая раздача файлов в обход всей авторизации приложения. Имена файлов на
# диске — случайный UUID (угадать нельзя), но сама раздача не проверяла вообще
# ничего: ссылка, однажды кому-то переданная или оставшаяся в истории браузера,
# работала бы вечно и для кого угодно, без сессии. Заменено авторизованными
# роутами: GET /documents/{id}/download и GET /reports/{id}/download — оба
# ниже, оба проверяют те же права, что и сама заявка/отчёт.
templates = Jinja2Templates(directory=os.path.join(APP_DIR, "templates"))


_STATUS_RU = {
    "draft": "Черновик",
    "new": "Новая заявка",
    "in_progress": "В работе",
    "clarification": "Уточнение",
    "rejected": "Отклонена",
    "archived": "Архив",
    "awaiting_customer_confirmation": "Ожидает подтверждения",
    "document_check": "Проверка документов",
    "closed": "Закрыта",
}

templates.env.globals["status_ru"] = _STATUS_RU.get


def _static_version(filename: str) -> str:
    """Версия статики по mtime файла — подставляется в ссылку (?v=...) в base.html.

    Без этого браузер держит style.css в эвристическом кеше (StaticFiles не отдаёт
    Cache-Control), и после обновления стилей показывается старая версия — из-за чего
    невидимые по умолчанию выпадающие панели выглядели как часть страницы.
    """
    try:
        return str(int(os.path.getmtime(os.path.join(APP_DIR, "static", filename))))
    except OSError:
        return "0"


templates.env.globals["static_version"] = _static_version


def _human_size(num_bytes: int) -> str:
    """Размер в человекочитаемом виде для подсказок в интерфейсе."""
    mb = num_bytes / (1024 * 1024)
    if mb >= 1:
        return f"{mb:g} МБ"
    return f"{num_bytes / 1024:g} КБ"


# Подсказки о лимитах загрузки берутся из тех же констант, что и проверки
# на сервере, — текст в интерфейсе не может разойтись с реальными правилами.
templates.env.globals["upload_max_file"] = _human_size(MAX_FILE_SIZE)
templates.env.globals["upload_max_total"] = _human_size(MAX_TOTAL_SIZE)
templates.env.globals["upload_max_files"] = MAX_FILES


def _formats_hint() -> str:
    """Перечень допустимых форматов для подсказки: расширения из того же
    множества, что проверяет сервер, без смысловых дублей (jpg/jpeg)."""
    exts = [e.lstrip(".").upper() for e in sorted(ALLOWED_FILE_EXTENSIONS)]
    merged: list[str] = []
    for ext in exts:
        if ext == "JPEG" and "JPG" in exts:
            continue  # показываем как «JPG», не дублируя «JPEG»
        merged.append(ext)
    return ", ".join(merged)


templates.env.globals["upload_formats"] = _formats_hint()

def render(request: Request, template: str, db: Session, **context):
    current_user = get_current_user(request, db)
    # Доступ к «Отчётам/Аудиту/Настройкам» — Руководитель и Исполнители.
    # (Делегатами могут быть только они же — см. матрицу прав, так что роль покрывает и делегатов.)
    can_view_analytics = bool(
        current_user and current_user.role in (UserRole.RUKOVODITEL, UserRole.ISPOLNITEL)
    )
    can_manage_delegations = bool(current_user and current_user.role == UserRole.RUKOVODITEL)
    # БР-131: навязчивый баннер о договорах, которым пора на валютный контроль —
    # виден всем, у кого вообще есть доступ к аналитике (Руководитель, Исполнители),
    # не только "ответственному" по конкретному договору — вычислить, кто именно
    # "ответственный" за договор (в отличие от заявки) было бы отдельной сущностью,
    # которой в первой версии нет; сознательное упрощение, см. vault.
    triggered_contracts = agent_analytics.get_triggered_contracts(db) if can_view_analytics else []
    return templates.TemplateResponse(
        request,
        template,
        {
            "current_user": current_user,
            "flash_messages": pop_flash(request),
            "can_view_analytics": can_view_analytics,
            "can_manage_delegations": can_manage_delegations,
            "triggered_contracts": triggered_contracts,
            **context,
        },
    )


async def _save_generic_attachments(
    db: Session, request_id: int, files: list[UploadFile], uploaded_by_id: int, existing_count: int, existing_total_size: int
) -> list[str]:
    """Сохраняет файлы, приложенные Заказчиком (document_type_code=None — не входят
    в формальный чек-лист закрывающих документов). Возвращает список предупреждений
    о файлах, которые не были сохранены из-за превышения лимитов."""
    warnings: list[str] = []
    count = existing_count
    total_size = existing_total_size

    req_dir = os.path.join(UPLOAD_DIR, str(request_id))
    os.makedirs(req_dir, exist_ok=True)

    for file in files:
        if not file or not file.filename:
            continue
        if count >= MAX_FILES:
            warnings.append(f"{file.filename}: превышен лимит в {MAX_FILES} файлов, не загружен")
            continue
        content = await file.read()
        size = len(content)
        if size > MAX_FILE_SIZE:
            warnings.append(f"{file.filename}: превышен лимит 50 Мб на файл, не загружен")
            continue
        if total_size + size > MAX_TOTAL_SIZE:
            warnings.append(f"{file.filename}: превышен общий лимит 500 Мб на заявку, не загружен")
            continue

        safe_name = f"{uuid.uuid4().hex}_{file.filename}"
        dest_path = os.path.join(req_dir, safe_name)
        with open(dest_path, "wb") as f:
            f.write(content)

        db.add(
            RequestDocument(
                request_id=request_id,
                document_type_code=None,
                file_name=file.filename,
                storage_path=dest_path,
                file_size_bytes=size,
                uploaded_by_id=uploaded_by_id,
            )
        )
        count += 1
        total_size += size

    return warnings


# --- Auth (упрощённая для MVP — без пароля, выбор пользователя) ---


@app.get("/")
def index():
    return RedirectResponse("/requests")


@app.get("/login")
def login_page(request: Request, db: Session = Depends(get_db)):
    """БЫЛО: выбор пользователя из списка без пароля (MVP-заглушка, см.
    AGENTS.md). Список пользователей на экране входа был сам по себе утечкой —
    любой, кто открыл /login, сразу видел, кто Руководитель."""
    return render(request, "login.html", db)


@app.post("/login")
def login_submit(request: Request, db: Session = Depends(get_db), email: str = Form(...), password: str = Form(...)):
    client_ip = request.client.host if request.client else None
    user = db.query(User).filter(User.email == email.strip().lower()).first()

    # Намеренно: при любом провале (нет такого email, деактивирован, нет
    # пароля, пароль не задан, заблокирован, неверный пароль) — один и тот же
    # текст ошибки, без уточнения, что именно не так. Иначе форма входа сама
    # подсказывает атакующему, какие email вообще существуют в системе
    # (user enumeration) — это ценная информация в компании из нескольких
    # человек, где по email легко восстановить ФИО.
    generic_error = "Неверный email или пароль."

    # Блокировка — по паре (аккаунт, IP), проверяется до сверки пароля и
    # до любой записи попытки, чтобы не плодить бессмысленные записи, пока
    # заблокировано. Если email не существует — блокировать нечего (нет
    # аккаунта), просто считаем попытку неудачной ниже.
    if user and user.is_active:
        locked, remaining = auth.lockout_status(db, user.id, client_ip)
        if locked:
            minutes = max(1, remaining // 60)
            flash(request, f"Слишком много неудачных попыток с этого адреса. Попробуйте снова через {minutes} мин.", "error")
            return RedirectResponse("/login", status_code=303)

    password_ok = bool(user and user.is_active and user.password_hash and auth.verify_password(password, user.password_hash))

    if not password_ok:
        auth.record_attempt(db, user.id if user else None, client_ip, success=False)
        if user:
            db.add(AuditLog(
                entity_type="user", entity_id=user.id, user_id=user.id,
                action_type=AuditActionType.LOGIN_FAILED, new_value=f"ip={client_ip}",
            ))
        db.commit()
        flash(request, generic_error, "error")
        return RedirectResponse("/login", status_code=303)

    auth.record_attempt(db, user.id, client_ip, success=True)
    request.session.clear()
    request.session["user_id"] = user.id
    db.add(AuditLog(
        entity_type="user", entity_id=user.id, user_id=user.id,
        action_type=AuditActionType.LOGIN, new_value=f"ip={client_ip}",
    ))
    db.commit()
    return RedirectResponse("/requests", status_code=303)


@app.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    """Было GET — состояние (разлогин) не должно меняться GET-запросом:
    <img src=".../logout"> на чужой странице тихо разлогинивал бы жертву."""
    user_id = request.session.get("user_id")
    user = db.get(User, user_id) if user_id else None
    request.session.clear()
    if user:
        db.add(AuditLog(
            entity_type="user",
            entity_id=user.id,
            user_id=user.id,
            action_type=AuditActionType.LOGOUT,
        ))
        db.commit()
    return RedirectResponse("/login")


@app.get("/account/change_password")
def change_password_form(request: Request, db: Session = Depends(get_db)):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    return render(request, "change_password.html", db)


@app.post("/account/change_password")
def change_password_submit(
    request: Request, db: Session = Depends(get_db),
    current_password: str = Form(...), new_password: str = Form(...), new_password_confirm: str = Form(...),
):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    if not user.password_hash or not auth.verify_password(current_password, user.password_hash):
        flash(request, "Текущий пароль неверен.", "error")
        return RedirectResponse("/account/change_password", status_code=303)
    if new_password != new_password_confirm:
        flash(request, "Новый пароль и подтверждение не совпадают.", "error")
        return RedirectResponse("/account/change_password", status_code=303)
    if len(new_password) < 8:
        flash(request, "Новый пароль должен быть не короче 8 символов.", "error")
        return RedirectResponse("/account/change_password", status_code=303)
    user.password_hash = auth.hash_password(new_password)
    db.add(AuditLog(entity_type="user", entity_id=user.id, user_id=user.id, action_type=AuditActionType.FIELD_CHANGE,
                     field_name="password_hash", old_value="(изменён пользователем)", new_value=None))
    db.commit()
    flash(request, "Пароль изменён.")
    return RedirectResponse("/requests", status_code=303)


@app.post("/settings/references/users/{user_id}/reset_password")
def reset_user_password(request: Request, user_id: int, db: Session = Depends(get_db), new_password: str = Form(...)):
    """Сброс пароля другому пользователю — только Руководитель (по аналогии
    с BR-018: это административное действие, не рабочее). Пароль сообщается
    человеку устно/в мессенджере — рассылки email в системе нет."""
    acting = _require_rukovoditel(request, db)
    if not acting:
        return RedirectResponse("/settings/references/users", status_code=303)
    target = db.get(User, user_id)
    if not target:
        return RedirectResponse("/settings/references/users", status_code=303)
    if len(new_password) < 8:
        flash(request, "Пароль должен быть не короче 8 символов.", "error")
        return RedirectResponse("/settings/references/users", status_code=303)
    target.password_hash = auth.hash_password(new_password)
    # Блокировка теперь считается по журналу попыток (LoginAttempt), не по
    # полю на User — сама "рассосётся" по расписанию, сбрасывать нечего.
    db.add(AuditLog(entity_type="user", entity_id=target.id, user_id=acting.id, action_type=AuditActionType.FIELD_CHANGE,
                     field_name="password_hash", old_value="(сброшен Руководителем)", new_value=None))
    db.commit()
    flash(request, f"Пароль для {target.full_name} сброшен.")
    return RedirectResponse("/settings/references/users", status_code=303)


def require_login(request: Request, db: Session):
    """BR-002: деактивированный пользователь не может работать в системе —
    проверка нужна на каждый запрос, не только в момент входа (см. разбор
    DeepSeek: иначе деактивация в середине открытой сессии не действует
    вплоть до истечения 8-часовой сессии)."""
    user = get_current_user(request, db)
    if not user:
        return None
    if not user.is_active:
        request.session.clear()
        flash(request, "Учётная запись деактивирована.", "error")
        return None
    return user


def _can_view_request(req: RequestModel, user: User) -> bool:
    """Найдено при разборе безопасности: страница заявки (и, следом, файлы
    документов/отчётов по ней) проверяла только require_login — ЧТО пользователь
    залогинен, но не ЧТО это его заявка. ID — обычный автоинкремент, значит
    любой Заказчик, подставив в URL соседний номер, видел чужие суммы,
    реквизиты получателя, комиссии агента и документы — из любого подразделения.
    Правила переходов статусов (status_machine.py) все эти проверки уже делали
    правильно — не хватало именно проверки на чтение.

    Руководитель и Исполнители видят все заявки (как и в списке /requests —
    там для них тоже нет фильтра по requester_id); Заказчику — только те,
    где он создатель или указанный Заказчик, той же логикой, что и в списке."""
    if user.role in (UserRole.RUKOVODITEL, UserRole.ISPOLNITEL):
        return True
    return req.created_by_id == user.id or req.requester_id == user.id


# --- Requests list & creation ---


@app.get("/requests")
def requests_list(request: Request, db: Session = Depends(get_db)):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")

    # Список целиком отдаётся браузеру (без пагинации), поэтому связи грузим
    # одним запросом: иначе каждая строка делает свои SELECT и получается N+1
    # (замеры: 1000 заявок — 1007 запросов и 946 мс против 1 запроса и 122 мс).
    # При переходе на серверную пагинацию фильтрацию нужно будет перенести на
    # сервер — см. ADR-008.
    query = (
        db.query(RequestModel)
        .options(
            joinedload(RequestModel.requester),
            joinedload(RequestModel.created_by),
            joinedload(RequestModel.division),
            joinedload(RequestModel.executor),
            joinedload(RequestModel.payment_details).joinedload(PaymentRequest.currency),
        )
    )
    if user.role == UserRole.ZAKAZCHIK:
        query = query.filter(RequestModel.requester_id == user.id)
    requests_ = query.order_by(RequestModel.id.desc()).all()
    return render(request, "requests_list.html", db, requests=requests_)


@app.post("/requests/bulk_delete")
def bulk_delete_requests(request: Request, db: Session = Depends(get_db), ids: list[str] = Form(...)):
    """BR-018: Руководитель может удалить несколько заявок сразу из списка заявок."""
    user = _require_rukovoditel(request, db)
    if not user:
        return RedirectResponse("/requests", status_code=303)

    deleted_numbers: list[str] = []
    for raw_id in ids:
        if not raw_id.isdigit():
            continue
        req = db.get(RequestModel, int(raw_id))
        if not req:
            continue
        _audit_request_deletion(db, req, user)
        _delete_request_files(req)
        deleted_numbers.append(req.number)
        db.delete(req)

    db.commit()
    if deleted_numbers:
        flash(request, f"Удалено заявок: {len(deleted_numbers)} ({', '.join(deleted_numbers)}).")
    else:
        flash(request, "Ничего не удалено — отмеченные заявки не найдены.", "error")
    return RedirectResponse("/requests", status_code=303)


# --- Экспорт отчётов (JSON API для кнопок CSV/XLSX в списке заявок) ---


@app.post("/api/reports/requests")
def api_report_request(payload: ReportRequestPayload, request: Request, db: Session = Depends(get_db)):
    """Сгенерировать отчёт (CSV/XLSX) по одной заявке и вернуть URL для скачивания.

    Фронтенд (requests_list.html) шлёт сюда POST с JSON {request_id, format, user_id}.
    user_id в теле игнорируется — авторизация берётся из сессии.
    """
    user = require_login(request, db)
    if not user:
        return JSONResponse({"error": "Не авторизован"}, status_code=401)

    export_format = (payload.format or "csv").lower()
    if export_format not in {"csv", "xlsx"}:
        return JSONResponse({"error": "Недопустимый формат. Доступно: csv, xlsx"}, status_code=400)

    try:
        report = generate_report(db, payload.request_id, export_format, user.id)
    except HTTPException as exc:
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
    except Exception as exc:  # непредвиденная ошибка генерации
        return JSONResponse({"error": f"Не удалось сгенерировать отчёт: {exc}"}, status_code=500)

    return JSONResponse({"download_url": f"/reports/{report.id}/download"})


@app.post("/api/reports/list")
def api_report_list(payload: ReportListPayload, request: Request, db: Session = Depends(get_db)):
    """Сгенерировать отчёт по всему списку заявок (как на странице /requests).

    Учитывает видимость: ZAKAZCHIK видит только свои заявки.
    Принимает опциональные фильтры для сужения выгрузки.
    """
    user = require_login(request, db)
    if not user:
        return JSONResponse({"error": "Не авторизован"}, status_code=401)

    export_format = (payload.format or "csv").lower()
    if export_format not in {"csv", "xlsx"}:
        return JSONResponse({"error": "Недопустимый формат. Доступно: csv, xlsx"}, status_code=400)

    # Правила видимости как в requests_list()
    filters: dict = {}
    if user.role == UserRole.ZAKAZCHIK:
        filters["requester_id"] = [user.id]
    if payload.request_type:
        filters["type"] = [payload.request_type]
    if payload.status:
        filters["status"] = [payload.status]
    if payload.division_id:
        filters["division_id"] = [payload.division_id]

    # По умолчанию — все осмысленные колонки (включая тип-специфичные)
    selected_fields = [
        "ID", "Номер", "Заголовок", "Описание", "Тип", "Статус", "Ожидаемая дата",
        "Создал", "Инициатор", "Исполнитель", "Подразделение", "Сумма", "Валюта",
        "Отправлено", "Закрыто",
        "Назначение платёжа", "Получатель", "Банк получателя", "IBAN", "SWIFT",
        "Метод оплаты", "Агент",
        "Метод оплаты (закупка)", "Покупатель", "Наценка", "Дата поставки",
        "Консультация",
    ]

    try:
        report = generate_report_list(db, selected_fields, filters, export_format, user.id)
    except HTTPException as exc:
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
    except Exception as exc:
        return JSONResponse({"error": f"Не удалось сгенерировать отчёт: {exc}"}, status_code=500)

    return JSONResponse({"download_url": f"/reports/{report.id}/download"})


def _reference_data(db: Session, include_inactive: bool = False) -> dict:
    """Справочники для выпадающих списков формы заявки.

    include_inactive=True — при редактировании существующей заявки: там нужно
    видеть и деактивированные записи, иначе текущее значение «потеряется»
    из списка и при сохранении подменится первым активным.
    """
    divisions_q = db.query(Division)
    currencies_q = db.query(Currency)
    buyer_q = db.query(BuyerCompany)
    if not include_inactive:
        divisions_q = divisions_q.filter(Division.is_active.is_(True))
        currencies_q = currencies_q.filter(Currency.is_active.is_(True))
        buyer_q = buyer_q.filter(BuyerCompany.is_active.is_(True))
    return dict(
        divisions=divisions_q.all(),
        currencies=currencies_q.all(),
        agents=db.query(Agent).filter(Agent.is_active.is_(True)).all(),
        buyer_companies=buyer_q.all(),
        zakazchiki=db.query(User).filter(
            User.role == UserRole.ZAKAZCHIK, User.is_active.is_(True)
        ).order_by(User.full_name).all(),
    )


_VALID_REQUEST_TYPES = {"payment", "purchase", "consultation"}


@app.get("/requests/new")
def new_request_type_select(request: Request, db: Session = Depends(get_db)):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    return render(request, "request_type_select.html", db)


@app.get("/requests/new/{req_type}")
def new_request_form(request: Request, req_type: str, db: Session = Depends(get_db)):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    if req_type not in _VALID_REQUEST_TYPES:
        return RedirectResponse("/requests/new")
    ctx = _reference_data(db)
    ctx["can_pick_requester"] = (
        user.role == UserRole.RUKOVODITEL or is_acting_rukovoditel(db, user)
    )
    ctx["can_create_as_executor"] = (
        user.role == UserRole.ISPOLNITEL and not is_acting_rukovoditel(db, user)
    )
    ctx["can_choose_payment_method"] = _can_choose_payment_method(user)
    ctx["current_user"] = user
    return render(request, "request_new.html", db, editing=False, req=None, req_type=req_type, **ctx)


def _next_request_number(req_id: int) -> str:
    """Строится из id, а не COUNT(*) — при параллельном создании COUNT(*) может
    дать одинаковый номер двум заявкам одновременно, id уникален всегда."""
    return f"REQ-{req_id:06d}"


@app.post("/requests/new/{req_type}")
async def create_request(
    request: Request,
    req_type: str,
    db: Session = Depends(get_db),
    title: str = Form(...),
    division_id: int = Form(...),
    expected_date: str = Form(""),
    description: str = Form(""),
    # payment fields
    purpose: str = Form(""),
    payment_purpose: str = Form(""),
    amount: str = Form(""),
    currency_id: str = Form(""),
    recipient_name: str = Form(""),
    recipient_country: str = Form(""),
    recipient_address: str = Form(""),
    recipient_bank: str = Form(""),
    account_number_iban: str = Form(""),
    swift_bic: str = Form(""),
    additional_payment_info: str = Form(""),
    payment_method: str = Form("bank"),
    agent_id: str = Form(""),
    # purchase fields
    buyer_company_id: str = Form(""),
    purchase_payment_method: str = Form("bank"),
    markup_notes: str = Form(""),
    delivery_date: str = Form(""),
    # consultation fields
    question_description: str = Form(""),
    # "от имени Заказчика" (BR-015): кто является заказчиком, если не текущий пользователь
    requester_id: str = Form(""),
    files: list[UploadFile] = File(default=[]),
):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    if req_type not in _VALID_REQUEST_TYPES:
        return RedirectResponse("/requests/new")

    # BR-016: способ оплаты и агент при платёжной заявке — поле Руководителя/Исполнителя,
    # Заказчик его не выбирает (ни на форме, ни отправкой произвольного значения напрямую).
    can_choose_payment_method = _can_choose_payment_method(user)

    exp_date = date.fromisoformat(expected_date) if expected_date else None

    # BR-015: Руководитель/делегат может создать заявку от имени Заказчика.
    # BR-017: Исполнитель — тоже может создавать заявки и выбирать Заказчика из списка.
    # requester_id из формы берём только если это разрешено и указан реальный пользователь.
    target_requester_id = user.id
    can_pick_requester = user.role == UserRole.RUKOVODITEL or is_acting_rukovoditel(db, user)
    can_create_as_executor = (
        user.role == UserRole.ISPOLNITEL and not can_pick_requester
    )
    if (can_pick_requester or can_create_as_executor) and requester_id:
        try:
            target_requester_id = int(requester_id)
        except ValueError:
            target_requester_id = user.id
        # валидация: указанный пользователь должен быть активным Заказчиком
        requester_user = db.get(User, target_requester_id)
        if not requester_user or requester_user.role != UserRole.ZAKAZCHIK or not requester_user.is_active:
            flash(request, "Указанный Заказчик не найден или неактивен.", "error")
            return RedirectResponse(f"/requests/new/{req_type}", status_code=303)

    req = RequestModel(
        number="",
        type=RequestType(req_type),
        status=RequestStatus.DRAFT,
        title=title,
        description=description or None,
        expected_date=exp_date,
        division_id=division_id,
        created_by_id=user.id,
        requester_id=target_requester_id,
    )
    db.add(req)
    db.flush()
    req.number = _next_request_number(req.id)

    if target_requester_id != user.id:
        db.add(
            AuditLog(
                entity_type="request",
                entity_id=req.id,
                user_id=user.id,
                action_type=AuditActionType.CREATED_FOR_REQUESTER,
                field_name="requester_id",
                old_value=str(user.id),
                new_value=str(target_requester_id),
            )
        )

    if req_type == RequestType.PAYMENT.value:
        if not currency_id:
            flash(request, "Выберите валюту.", "error")
            return RedirectResponse(f"/requests/new/{req_type}", status_code=303)
        currency = db.get(Currency, int(currency_id))
        rate, is_stale = get_rate_for_today(db, currency)
        amount_dec = amount or "0"
        rate_at_request = rate
        amount_rub = _rub_amount(amount_dec, rate)
        req.payment_details = PaymentRequest(
            purpose=purpose,
            payment_purpose=payment_purpose,
            amount=amount_dec,
            currency_id=currency.id,
            recipient_name=recipient_name,
            recipient_country=recipient_country,
            recipient_address=recipient_address,
            recipient_bank=recipient_bank,
            account_number_iban=account_number_iban,
            swift_bic=swift_bic,
            additional_payment_info=additional_payment_info or None,
            payment_method=PaymentMethod(payment_method) if (can_choose_payment_method and payment_method) else None,
            agent_id=int(agent_id) if (can_choose_payment_method and agent_id) else None,
            rate_at_request=rate_at_request,
            amount_rub_at_request=amount_rub,
        )
        if is_stale and rate is not None:
            flash(request, "Курс ЦБ на сегодня недоступен, использован последний известный курс (устаревший).", "error")
        elif rate is None:
            flash(request, "Курс ЦБ не подтверждён — кэш пуст и cbr.ru недоступен.", "error")
    elif req_type == RequestType.PURCHASE.value:
        req.purchase_details = PurchaseRequest(
            buyer_company_id=int(buyer_company_id),
            payment_method=PaymentMethod(purchase_payment_method),
            markup_notes=markup_notes or None,
            delivery_date=date.fromisoformat(delivery_date) if delivery_date else None,
        )
    elif req_type == RequestType.CONSULTATION.value:
        req.consultation_details = ConsultationRequest(question_description=question_description)

    db.flush()  # нужен req.id для сохранения вложений
    warnings = await _save_generic_attachments(db, req.id, files, user.id, existing_count=0, existing_total_size=0)

    db.commit()
    flash(request, f"Заявка {req.number} создана (черновик). Не забудьте подать её.")
    for w in warnings:
        flash(request, w, "error")
    return RedirectResponse(f"/requests/{req.id}", status_code=303)


def _can_choose_payment_method(user: User) -> bool:
    """BR-016: способ оплаты (прямой банк / агент) при платёжной заявке выбирают
    Руководитель и Исполнители — это решение казначейства, а не Заказчика."""
    return user.role in (UserRole.RUKOVODITEL, UserRole.ISPOLNITEL)


def _require_editable_draft(db: Session, request: Request, request_id: int, user: User):
    """Общая проверка для редактирования: заявка существует, и либо (а) текущий
    пользователь — её автор и заявка в статусе Черновик, либо (б) пользователь —
    Руководитель (BR-018: Руководитель может редактировать любую заявку, в любом
    статусе, не только свой черновик — каждое изменённое поле пишется в аудит той
    же механикой `_audit_field_change`, что и обычное редактирование черновика).

    Проверка намеренно НЕ пишет в аудит: её вызывает и GET-форма редактирования,
    а открытие формы сохранением не является. Маркерная запись
    MANAGER_EDITED_REQUEST делается в самом обработчике сохранения
    (`edit_request_submit`) через `_audit_manager_override`, если редактирование
    шло в обход обычных прав.

    Возвращает (req, error_redirect_or_None)."""
    req = db.get(RequestModel, request_id)
    if not req:
        return None, RedirectResponse("/requests")
    is_own_draft = req.created_by_id == user.id and req.status == RequestStatus.DRAFT
    is_manager_override = user.role == UserRole.RUKOVODITEL
    if not is_own_draft and not is_manager_override:
        flash(request, "Редактировать можно только собственный черновик.", "error")
        return None, RedirectResponse(f"/requests/{request_id}", status_code=303)
    return req, None


def _is_manager_override(db: Session, req: RequestModel, user: User) -> bool:
    """True, если Руководитель редактирует заявку в обход обычных прав —
    то есть не свой черновик (BR-018)."""
    own_draft = req.created_by_id == user.id and req.status == RequestStatus.DRAFT
    return user.role == UserRole.RUKOVODITEL and not own_draft


def _audit_manager_override(db: Session, req: RequestModel, user: User) -> None:
    """BR-018: маркерная запись в аудите — редактирование в обход обычных прав
    (не свой черновик). Пишется только при фактическом сохранении, чтобы это было
    видно одной строкой, а не только по совокупности отдельных FIELD_CHANGE."""
    db.add(AuditLog(
        entity_type="request", entity_id=req.id, user_id=user.id,
        action_type=AuditActionType.MANAGER_EDITED_REQUEST,
        old_value=f"status={req.status.value}; created_by_id={req.created_by_id}",
    ))


@app.get("/requests/{request_id}/edit")
def edit_request_form(request: Request, request_id: int, db: Session = Depends(get_db)):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    req, err = _require_editable_draft(db, request, request_id, user)
    if err:
        return err
    return render(
        request, "request_new.html", db, editing=True, req=req,
        can_choose_payment_method=_can_choose_payment_method(user),
        **_reference_data(db, include_inactive=True),
    )


@app.post("/requests/{request_id}/edit")
async def edit_request_submit(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    title: str = Form(...),
    division_id: int = Form(...),
    expected_date: str = Form(""),
    description: str = Form(""),
    purpose: str = Form(""),
    payment_purpose: str = Form(""),
    amount: str = Form(""),
    currency_id: str = Form(""),
    recipient_name: str = Form(""),
    recipient_country: str = Form(""),
    recipient_address: str = Form(""),
    recipient_bank: str = Form(""),
    account_number_iban: str = Form(""),
    swift_bic: str = Form(""),
    additional_payment_info: str = Form(""),
    payment_method: str = Form("bank"),
    agent_id: str = Form(""),
    buyer_company_id: str = Form(""),
    purchase_payment_method: str = Form("bank"),
    markup_notes: str = Form(""),
    delivery_date: str = Form(""),
    question_description: str = Form(""),
    files: list[UploadFile] = File(default=[]),
):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    req, err = _require_editable_draft(db, request, request_id, user)
    if err:
        return err

    # BR-018: редактирование Руководителем в обход обычных прав — маркерная запись
    # в аудите. Делается здесь (а не в _require_editable_draft), потому что та же
    # проверка используется GET-формой: открытие формы сохранением не является.
    manager_override = _is_manager_override(db, req, user)

    # BR-016: см. create_request — то же ограничение действует и при редактировании черновика.
    can_choose_payment_method = _can_choose_payment_method(user)

    # Аудит изменений полей (BR-071): фиксируем только реально изменившиеся.
    _audit_field_change(db, req, user, "title", req.title, title)
    req.title = title
    _audit_field_change(db, req, user, "division_id", req.division_id, division_id)
    req.division_id = division_id
    old_expected = req.expected_date.isoformat() if req.expected_date else None
    new_expected = expected_date or None
    _audit_field_change(db, req, user, "expected_date", old_expected, new_expected)
    req.expected_date = date.fromisoformat(expected_date) if expected_date else None
    _audit_field_change(db, req, user, "description", req.description, description or None)
    req.description = description or None

    if req.type == RequestType.PAYMENT:
        if not currency_id:
            flash(request, "Выберите валюту.", "error")
            return RedirectResponse(f"/requests/{request_id}/edit", status_code=303)
        pd = req.payment_details
        currency = db.get(Currency, int(currency_id))
        rate, is_stale = get_rate_for_today(db, currency)
        amount_dec = amount or "0"
        _audit_field_change(db, req, user, "purpose", pd.purpose, purpose)
        pd.purpose = purpose
        _audit_field_change(db, req, user, "payment_purpose", pd.payment_purpose, payment_purpose)
        pd.payment_purpose = payment_purpose
        _audit_field_change(db, req, user, "amount", pd.amount, amount_dec)
        pd.amount = amount_dec
        _audit_field_change(db, req, user, "currency_id", pd.currency_id, currency.id)
        pd.currency_id = currency.id
        _audit_field_change(db, req, user, "recipient_name", pd.recipient_name, recipient_name)
        pd.recipient_name = recipient_name
        _audit_field_change(db, req, user, "recipient_country", pd.recipient_country, recipient_country)
        pd.recipient_country = recipient_country
        _audit_field_change(db, req, user, "recipient_address", pd.recipient_address, recipient_address)
        pd.recipient_address = recipient_address
        _audit_field_change(db, req, user, "recipient_bank", pd.recipient_bank, recipient_bank)
        pd.recipient_bank = recipient_bank
        _audit_field_change(db, req, user, "account_number_iban", pd.account_number_iban, account_number_iban)
        pd.account_number_iban = account_number_iban
        _audit_field_change(db, req, user, "swift_bic", pd.swift_bic, swift_bic)
        pd.swift_bic = swift_bic
        _audit_field_change(db, req, user, "additional_payment_info", pd.additional_payment_info, additional_payment_info or None)
        pd.additional_payment_info = additional_payment_info or None
        if can_choose_payment_method:
            _audit_field_change(db, req, user, "payment_method", pd.payment_method.value if pd.payment_method else None, payment_method or None)
            pd.payment_method = PaymentMethod(payment_method) if payment_method else None
            _audit_field_change(db, req, user, "agent_id", pd.agent_id, int(agent_id) if agent_id else None)
            pd.agent_id = int(agent_id) if agent_id else None
        # иначе (Заказчик) — поле скрыто в форме; значение, выставленное ранее
        # Руководителем/Исполнителем (или ещё не выставленное), не трогаем.
        pd.rate_at_request = rate
        pd.amount_rub_at_request = _rub_amount(amount_dec, rate)
        if rate is None:
            flash(request, "Курс ЦБ не подтверждён — кэш пуст и cbr.ru недоступен.", "error")
    elif req.type == RequestType.PURCHASE:
        pd = req.purchase_details
        _audit_field_change(db, req, user, "buyer_company_id", pd.buyer_company_id, int(buyer_company_id))
        pd.buyer_company_id = int(buyer_company_id)
        _audit_field_change(db, req, user, "purchase_payment_method", pd.payment_method.value if pd.payment_method else None, purchase_payment_method or None)
        pd.payment_method = PaymentMethod(purchase_payment_method)
        _audit_field_change(db, req, user, "markup_notes", pd.markup_notes, markup_notes or None)
        pd.markup_notes = markup_notes or None
        _audit_field_change(db, req, user, "delivery_date", pd.delivery_date.isoformat() if pd.delivery_date else None, delivery_date or None)
        pd.delivery_date = date.fromisoformat(delivery_date) if delivery_date else None
    elif req.type == RequestType.CONSULTATION:
        _audit_field_change(
            db, req, user, "question_description",
            req.consultation_details.question_description, question_description,
        )
        req.consultation_details.question_description = question_description

    existing_docs = db.query(RequestDocument).filter(RequestDocument.request_id == req.id).all()
    existing_count = len(existing_docs)
    existing_total_size = sum(d.file_size_bytes for d in existing_docs)
    warnings = await _save_generic_attachments(
        db, req.id, files, user.id, existing_count=existing_count, existing_total_size=existing_total_size
    )

    if manager_override:
        _audit_manager_override(db, req, user)

    db.commit()
    flash(request, "Черновик обновлён.")
    for w in warnings:
        flash(request, w, "error")
    return RedirectResponse(f"/requests/{request_id}", status_code=303)


@app.post("/requests/{request_id}/documents/{doc_id}/delete")
def delete_document(request: Request, request_id: int, doc_id: int, db: Session = Depends(get_db)):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    req = db.get(RequestModel, request_id)
    if not req:
        return RedirectResponse("/requests")
    doc = db.get(RequestDocument, doc_id)
    if not doc or doc.request_id != request_id:
        flash(request, "Документ не найден.", "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)

    via_rukovoditel = is_acting_rukovoditel(db, user)
    # Кто может удалять:
    # - автор черновика может удалять вспомогательные файлы (document_type_code=None)
    # - Исполнитель (или Руководитель) может удалять документы, которые сам загрузил
    can_delete = False
    if req.status == RequestStatus.DRAFT and req.created_by_id == user.id and doc.document_type_code is None:
        can_delete = True
    elif doc.uploaded_by_id == user.id and doc.document_type_code is not None and (
        req.executor_id == user.id or via_rukovoditel
    ):
        can_delete = True

    if not can_delete:
        flash(request, "Нет права на удаление этого документа.", "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)

    os.remove(doc.storage_path) if os.path.exists(doc.storage_path) else None
    db.delete(doc)
    db.commit()
    flash(request, "Документ удалён.")
    # Перенаправляем обратно туда, откуда пришли: /edit для черновика, /requests/{id} для остальных
    if req.status == RequestStatus.DRAFT:
        return RedirectResponse(f"/requests/{request_id}/edit", status_code=303)
    return RedirectResponse(f"/requests/{request_id}", status_code=303)


# --- Request detail & actions ---


def _build_detail_context(request: Request, db: Session, req: RequestModel, user: User):
    is_creator = req.created_by_id == user.id
    is_requester = req.requester_id == user.id
    is_executor = req.executor_id == user.id
    acting_ruk = is_acting_rukovoditel(db, user)

    rejection_reason = None
    if req.status == RequestStatus.REJECTED:
        for h in reversed(req.status_history):
            if h.to_status == RequestStatus.REJECTED:
                rejection_reason = h.comment
                break

    can_upload_document = is_executor and req.status in (
        RequestStatus.IN_PROGRESS,
        RequestStatus.AWAITING_CUSTOMER_CONFIRMATION,
        RequestStatus.DOCUMENT_CHECK,
    )
    attachments = [d for d in req.documents if d.document_type_code is None]
    last_proposal = None
    if req.payment_details and req.payment_details.terms_proposals:
        last_proposal = req.payment_details.terms_proposals[-1]

    return dict(
        req=req,
        can_submit=is_creator and req.status == RequestStatus.DRAFT,
        # BR-018: Руководитель может редактировать любую заявку (не только свой черновик).
        can_edit=(is_creator and req.status == RequestStatus.DRAFT) or user.role == UserRole.RUKOVODITEL,
        manager_override_edit=user.role == UserRole.RUKOVODITEL and not (is_creator and req.status == RequestStatus.DRAFT),
        # BR-018: Руководитель может удалить любую заявку (одну или несколько — см. /requests/bulk_delete).
        can_delete=user.role == UserRole.RUKOVODITEL,
        can_assign=acting_ruk and req.status == RequestStatus.NEW,
        can_reassign=acting_ruk and req.status == RequestStatus.IN_PROGRESS,
        can_self_assign=user.role in (UserRole.ISPOLNITEL, UserRole.RUKOVODITEL) and req.status == RequestStatus.NEW and not is_executor,
        can_acknowledge_rejection=is_creator and req.status == RequestStatus.REJECTED,
        rejection_reason=rejection_reason,
        can_request_clarification=(is_executor or acting_ruk) and req.status in (RequestStatus.IN_PROGRESS, RequestStatus.NEW),
        can_answer_clarification=is_requester and req.status == RequestStatus.CLARIFICATION,
        can_propose_terms=is_executor and req.status == RequestStatus.IN_PROGRESS and req.payment_details is not None,
        can_accept_terms=is_requester and req.status == RequestStatus.TERMS_PROPOSED,
        can_reject_terms=is_requester and req.status == RequestStatus.TERMS_PROPOSED,
        last_terms_proposal=last_proposal,
        can_mark_done=is_executor and req.status == RequestStatus.IN_PROGRESS,
        can_confirm_execution=(is_requester or acting_ruk) and req.status == RequestStatus.AWAITING_CUSTOMER_CONFIRMATION,
        can_send_to_manager=is_executor and req.status == RequestStatus.DOCUMENT_CHECK,
        can_manager_close=acting_ruk and req.status == RequestStatus.MANAGER_REVIEW,
        can_rework=acting_ruk and req.status == RequestStatus.MANAGER_REVIEW,
        can_upload_document=can_upload_document,
        acting_ruk=acting_ruk,
        # Полная история заявки доступна тем же ролям, что и раздел «Аудит».
        can_view_history=user.role in (UserRole.RUKOVODITEL, UserRole.ISPOLNITEL),
        attachments=attachments,
        executors=db.query(User)
        .filter(User.role.in_([UserRole.ISPOLNITEL, UserRole.RUKOVODITEL]))
        .order_by(User.role, User.full_name)
        .all(),
        missing_documents=missing_required_documents(db, req) if can_upload_document else [],
        doc_type_options=available_document_types(db, req) if can_upload_document else [],
        can_override_requirements=acting_ruk and req.status in (
            RequestStatus.IN_PROGRESS,
            RequestStatus.AWAITING_CUSTOMER_CONFIRMATION,
            RequestStatus.DOCUMENT_CHECK,
        ) and req.type != RequestType.CONSULTATION,
        doc_type_overrides={
            o.document_type_code: o.is_required_override
            for o in db.query(RequestDocumentRequirement).filter(
                RequestDocumentRequirement.request_id == req.id
            )
        },
        agents=db.query(Agent).filter(Agent.is_active.is_(True)).all(),
        currencies=db.query(Currency).filter(Currency.is_active.is_(True)).all(),
        # БР-131: плоский список договоров для формы согласования условий —
        # без JS-фильтрации по выбранному агенту (форма и так без динамики
        # нигде больше), подпись каждого варианта включает код агента.
        agent_contracts=db.query(AgentContract).order_by(AgentContract.number).all(),
    )


def _load_request_for_detail(db: Session, request_id: int):
    """Заявка со всеми связями, которые читает карточка (request_detail.html).

    Без этого каждая связь (requester, division, executor, payment_details.currency,
    agent, subagent, executions, status_history, comments, documents, purchase_details
    .buyer_company) грузится отдельным SELECT — на одну карточку уходило 14–19
    запросов вместо одного.
    """
    return (
        db.query(RequestModel)
        .options(
            joinedload(RequestModel.requester),
            joinedload(RequestModel.created_by),
            joinedload(RequestModel.division),
            joinedload(RequestModel.executor),
            joinedload(RequestModel.status_history),
            joinedload(RequestModel.comments),
            joinedload(RequestModel.documents),
            joinedload(RequestModel.document_requirements),
            joinedload(RequestModel.payment_details).joinedload(PaymentRequest.currency),
            joinedload(RequestModel.payment_details).joinedload(PaymentRequest.agent),
            joinedload(RequestModel.payment_details).joinedload(PaymentRequest.subagent),
            joinedload(RequestModel.payment_details).joinedload(PaymentRequest.executions),
            joinedload(RequestModel.payment_details).joinedload(PaymentRequest.terms_proposals),
            joinedload(RequestModel.purchase_details).joinedload(PurchaseRequest.buyer_company),
            joinedload(RequestModel.consultation_details),
        )
        .filter(RequestModel.id == request_id)
        .first()
    )


@app.get("/requests/{request_id}")
def request_detail(request: Request, request_id: int, db: Session = Depends(get_db)):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    req = _load_request_for_detail(db, request_id)
    if not req:
        return RedirectResponse("/requests")
    if not _can_view_request(req, user):
        flash(request, "У вас нет доступа к этой заявке.", "error")
        return RedirectResponse("/requests", status_code=303)
    ctx = _build_detail_context(request, db, req, user)
    return render(request, "request_detail.html", db, **ctx)


@app.get("/documents/{document_id}/download")
def download_document(request: Request, document_id: int, db: Session = Depends(get_db)):
    """Заменяет прежний app.mount("/uploads", ...) — та же проверка прав,
    что и на самой странице заявки (_can_view_request), вместо голой раздачи
    файлов в обход авторизации. См. комментарий у StaticFiles-роутов выше."""
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    doc = db.get(RequestDocument, document_id)
    if not doc:
        return RedirectResponse("/requests")
    req = db.get(RequestModel, doc.request_id)
    if not req or not _can_view_request(req, user):
        flash(request, "У вас нет доступа к этому документу.", "error")
        return RedirectResponse("/requests", status_code=303)
    if not os.path.exists(doc.storage_path):
        flash(request, "Файл не найден на сервере.", "error")
        return RedirectResponse(f"/requests/{req.id}", status_code=303)
    return FileResponse(doc.storage_path, filename=doc.file_name)


@app.get("/reports/{report_id}/download")
def download_report(request: Request, report_id: int, db: Session = Depends(get_db)):
    """Та же замена, что и у документов — отчёты содержат те же суммы/реквизиты
    в агрегате, зачастую по многим заявкам сразу. Доступ — тот же уровень, что
    и для генерации отчётов (_require_analytics_access), а не владение одной
    конкретной заявкой: отчёт по определению не про одну заявку."""
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")
    rep = db.get(Report, report_id)
    if not rep:
        return RedirectResponse("/reports")
    if not os.path.exists(rep.file_path):
        flash(request, "Файл отчёта не найден на сервере.", "error")
        return RedirectResponse("/reports", status_code=303)
    media_type = "text/csv" if rep.file_path.endswith(".csv") else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return FileResponse(rep.file_path, filename=os.path.basename(rep.file_path), media_type=media_type)


@app.get("/requests/{request_id}/history")
def request_history_view(request: Request, request_id: int, db: Session = Depends(get_db)):
    """Полная история одной заявки (выгрузка из аудита) — только Руководитель/делегат."""
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")
    data = request_history_report(db, request_id)
    if not data:
        return RedirectResponse("/requests")
    return render(request, "reports/request_history.html", db, **data)


def _do_transition(request: Request, db: Session, request_id: int, fn, *args):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    req = db.get(RequestModel, request_id)
    if not req:
        return RedirectResponse("/requests")
    try:
        fn(db, req, user, *args)
        db.commit()
        flash(request, "Готово.")
    except status_machine.TransitionError as e:
        db.rollback()
        flash(request, str(e), "error")
    return RedirectResponse(f"/requests/{request_id}", status_code=303)


@app.post("/requests/{request_id}/submit")
def action_submit(request: Request, request_id: int, db: Session = Depends(get_db)):
    return _do_transition(request, db, request_id, status_machine.submit)


@app.post("/requests/{request_id}/delete")
def delete_request(request: Request, request_id: int, db: Session = Depends(get_db)):
    """BR-018: Руководитель может удалить одну заявку (в любом статусе)."""
    user = _require_rukovoditel(request, db)
    if not user:
        return RedirectResponse(f"/requests/{request_id}", status_code=303)
    req = db.get(RequestModel, request_id)
    if not req:
        return RedirectResponse("/requests")
    number = req.number
    _audit_request_deletion(db, req, user)
    _delete_request_files(req)
    db.delete(req)
    db.commit()
    flash(request, f"Заявка {number} удалена.")
    return RedirectResponse("/requests", status_code=303)


@app.post("/requests/{request_id}/assign")
def action_assign(request: Request, request_id: int, executor_id: int = Form(...), db: Session = Depends(get_db)):
    return _do_transition(request, db, request_id, status_machine.assign_executor, executor_id)


@app.post("/requests/{request_id}/reject")
def action_reject(request: Request, request_id: int, reason: str = Form(...), db: Session = Depends(get_db)):
    return _do_transition(request, db, request_id, status_machine.reject, reason)


@app.post("/requests/{request_id}/acknowledge_rejection")
def action_acknowledge(request: Request, request_id: int, db: Session = Depends(get_db)):
    return _do_transition(request, db, request_id, status_machine.acknowledge_rejection)


@app.post("/requests/{request_id}/request_clarification")
def action_request_clarification(
    request: Request, request_id: int, question: str = Form(...), db: Session = Depends(get_db)
):
    return _do_transition(request, db, request_id, status_machine.request_clarification, question)


@app.post("/requests/{request_id}/answer_clarification")
def action_answer_clarification(
    request: Request, request_id: int, answer: str = Form(...), db: Session = Depends(get_db)
):
    return _do_transition(request, db, request_id, status_machine.answer_clarification, answer)


@app.post("/requests/{request_id}/mark_done")
def action_mark_done(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    executed_at: str = Form(""),
    executed_amount: str = Form(""),
    executed_currency_id: str = Form(""),
    executed_method: str = Form(""),
    operation_id: str = Form(""),
    execution_comment: str = Form(""),
):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    req = db.get(RequestModel, request_id)
    if not req:
        return RedirectResponse("/requests")
    try:
        # BR-080/081/082: для платёжных заявок фиксируем фактическое исполнение
        # (отдельная сущность). Для закупки/консультации отдельного исполнения нет.
        if req.payment_details:
            exec_date = date.fromisoformat(executed_at) if executed_at else None
            if exec_date is None:
                flash(request, "Укажите дату фактического исполнения.", "error")
                return RedirectResponse(f"/requests/{request_id}", status_code=303)
            if not executed_amount:
                flash(request, "Укажите фактически исполненную сумму.", "error")
                return RedirectResponse(f"/requests/{request_id}", status_code=303)
            if not executed_currency_id:
                flash(request, "Укажите валюту исполнения.", "error")
                return RedirectResponse(f"/requests/{request_id}", status_code=303)
            execution = PaymentExecution(
                payment_request_id=req.payment_details.request_id,
                executed_at=exec_date,
                amount=Decimal(executed_amount),
                currency_id=int(executed_currency_id),
                method=PaymentMethod(executed_method) if executed_method else None,
                operation_id=operation_id or None,
                comment=execution_comment or None,
                created_by_id=user.id,
            )
            db.add(execution)
            db.flush()
            db.add(
                AuditLog(
                    entity_type="request",
                    entity_id=req.id,
                    user_id=user.id,
                    action_type=AuditActionType.EXECUTION_RECORDED,
                    field_name="execution",
                    new_value=f"{executed_amount} {execution.currency.code if execution.currency else ''}",
                )
            )
        status_machine.mark_execution_done(db, req, user)
        db.commit()
        flash(request, "Исполнение отмечено как завершённое.")
    except status_machine.TransitionError as e:
        db.rollback()
        flash(request, str(e), "error")
    return RedirectResponse(f"/requests/{request_id}", status_code=303)


@app.post("/requests/{request_id}/confirm_execution")
def action_confirm_execution(request: Request, request_id: int, db: Session = Depends(get_db)):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    req = db.get(RequestModel, request_id)
    if not req:
        return RedirectResponse("/requests")
    try:
        status_machine.confirm_execution(db, req, user)
        # фиксируем курс ЦБ на дату фактического исполнения (см. заявки на платежи.md,
        # раздел "Подтверждение исполнения Заказчиком") — в запись PaymentExecution,
        # а не только в заявку. Обратно совместимо: старые поля заявки тоже заполняем.
        if req.payment_details:
            rate, is_stale = get_rate_for_today(db, req.payment_details.currency)
            if rate is not None:
                req.payment_details.rate_at_execution = rate
                req.payment_details.amount_rub_at_execution = _rub_amount(req.payment_details.amount, rate)
                if req.payment_details.executions:
                    ex = req.payment_details.executions[-1]
                    ex.rate = rate
                    ex.amount_rub = _rub_amount(ex.amount, rate)
            # БР-131, порог 1 (2 800 000 ₽): проверяем именно здесь, а не на
            # шаге mark_execution_done — тут уже зафиксированы rate_at_execution
            # и amount_rub, запись исполнения этого платежа считается полной.
            if req.payment_details.contract_id is not None:
                agent_analytics.check_threshold_on_execution(db, req.payment_details.contract_id, user.id)
        db.commit()
        flash(request, "Исполнение подтверждено.")
    except status_machine.TransitionError as e:
        db.rollback()
        flash(request, str(e), "error")
    return RedirectResponse(f"/requests/{request_id}", status_code=303)


@app.post("/requests/{request_id}/confirm_documents")
def action_confirm_documents(request: Request, request_id: int, db: Session = Depends(get_db)):
    return _do_transition(request, db, request_id, status_machine.confirm_documents_complete)


@app.post("/requests/{request_id}/self_assign")
def action_self_assign(request: Request, request_id: int, db: Session = Depends(get_db)):
    return _do_transition(request, db, request_id, status_machine.self_assign)


@app.post("/requests/{request_id}/propose_terms")
def action_propose_terms(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    proposed_payment_method: str = Form(...),
    proposed_agent_id: str = Form(""),
    proposed_subagent_id: str = Form(""),
    commission_amount: str = Form(...),
    proposed_rate: str = Form(...),
    proposed_execution_deadline: str = Form(""),
    proposed_contract_id: str = Form(""),
    commission_includes_vat: str = Form(""),
):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    req = db.get(RequestModel, request_id)
    if not req:
        return RedirectResponse("/requests")
    if not req.payment_details:
        flash(request, "Согласование условий только для платежей.", "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)

    agent_id = int(proposed_agent_id) if proposed_agent_id else None
    subagent_id = int(proposed_subagent_id) if proposed_subagent_id else None
    contract_id = int(proposed_contract_id) if proposed_contract_id else None
    vat_flag = {"true": True, "false": False}.get(commission_includes_vat, None)

    # BR-120: не более двух уровней, Агент и Субагент не могут совпадать.
    if proposed_payment_method == "agent":
        if agent_id is None:
            flash(request, "Укажите Агента для способа 'через агента'.", "error")
            return RedirectResponse(f"/requests/{request_id}", status_code=303)
        if subagent_id is not None and subagent_id == agent_id:
            flash(request, "Агент и Субагент не могут совпадать (BR-120).", "error")
            return RedirectResponse(f"/requests/{request_id}", status_code=303)
    else:  # bank
        agent_id = None
        subagent_id = None

    deadline = date.fromisoformat(proposed_execution_deadline) if proposed_execution_deadline else None
    if deadline is None:
        flash(request, "Укажите срок исполнения (BR-121).", "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)

    try:
        proposal = PaymentTermsProposal(
            payment_request_id=req.payment_details.request_id,
            proposed_payment_method=PaymentMethod(proposed_payment_method),
            proposed_agent_id=agent_id,
            proposed_subagent_id=subagent_id,
            commission_amount=commission_amount,
            proposed_rate=proposed_rate,
            proposed_execution_deadline=deadline,
            proposed_by_id=user.id,
            proposed_contract_id=contract_id,
            commission_includes_vat=vat_flag,
        )
        db.add(proposal)
        db.flush()
        status_machine.propose_terms(db, req, user)
        # БР-131, порог 2 (2 900 000 ₽): проверяем ДО commit, чтобы запись в
        # аудит о срабатывании попала в ту же транзакцию, что и сама заявка.
        if contract_id is not None:
            planned_rub = _rub_amount(Decimal(commission_amount), Decimal(proposed_rate)) \
                if req.payment_details.currency.code != "RUB" else Decimal(commission_amount)
            agent_analytics.check_threshold_on_proposal(db, contract_id, planned_rub, user.id)
        db.commit()
        flash(request, "Условия предложены.")
    except status_machine.TransitionError as e:
        db.rollback()
        flash(request, str(e), "error")
    return RedirectResponse(f"/requests/{request_id}", status_code=303)


@app.post("/requests/{request_id}/accept_terms")
def action_accept_terms(request: Request, request_id: int, db: Session = Depends(get_db)):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    req = db.get(RequestModel, request_id)
    if not req:
        return RedirectResponse("/requests")
    try:
        if req.payment_details and req.payment_details.terms_proposals:
            last = req.payment_details.terms_proposals[-1]
            last.decision = PaymentTermsDecision.ACCEPTED
            last.decided_by_id = user.id
            req.payment_details.payment_method = last.proposed_payment_method
            req.payment_details.agent_id = last.proposed_agent_id
            req.payment_details.subagent_id = last.proposed_subagent_id
            req.payment_details.agreed_commission_amount = last.commission_amount
            req.payment_details.agreed_rate = last.proposed_rate
            req.payment_details.agreed_execution_deadline = last.proposed_execution_deadline
            req.payment_details.contract_id = last.proposed_contract_id
            req.payment_details.commission_includes_vat = last.commission_includes_vat
        status_machine.accept_terms(db, req, user)
        db.commit()
        flash(request, "Условия приняты.")
    except status_machine.TransitionError as e:
        db.rollback()
        flash(request, str(e), "error")
    return RedirectResponse(f"/requests/{request_id}", status_code=303)


@app.post("/requests/{request_id}/reject_terms")
def action_reject_terms(
    request: Request, request_id: int, reason: str = Form(...), db: Session = Depends(get_db)
):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    req = db.get(RequestModel, request_id)
    if not req:
        return RedirectResponse("/requests")
    try:
        if req.payment_details and req.payment_details.terms_proposals:
            last = req.payment_details.terms_proposals[-1]
            last.decision = PaymentTermsDecision.REJECTED
            last.decision_comment = reason
            last.decided_by_id = user.id
        status_machine.reject_terms(db, req, user, reason)
        db.commit()
        flash(request, "Условия отклонены.")
    except status_machine.TransitionError as e:
        db.rollback()
        flash(request, str(e), "error")
    return RedirectResponse(f"/requests/{request_id}", status_code=303)


@app.post("/requests/{request_id}/manager_close")
def action_manager_close(request: Request, request_id: int, db: Session = Depends(get_db)):
    return _do_transition(request, db, request_id, status_machine.manager_close)


@app.post("/requests/{request_id}/rework")
def action_rework(
    request: Request, request_id: int, reason: str = Form(...), db: Session = Depends(get_db)
):
    return _do_transition(request, db, request_id, status_machine.rework_from_manager, reason)


@app.post("/requests/{request_id}/comments")
async def action_add_comment(
    request: Request,
    request_id: int,
    content: str = Form(...),
    file: UploadFile = File(None),
    db: Session = Depends(get_db),
):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")
    comment = RequestComment(request_id=request_id, author_id=user.id, content=content)
    db.add(comment)
    db.flush()

    if file and file.filename:
        is_valid, validation_error = _validate_uploaded_file(file)
        if not is_valid:
            flash(request, validation_error or "Недопустимый файл.", "error")
            db.rollback()
            return RedirectResponse(f"/requests/{request_id}", status_code=303)

        req_dir = os.path.join(UPLOAD_DIR, str(request_id))
        os.makedirs(req_dir, exist_ok=True)
        safe_name = _stored_filename(file.filename)
        dest_path = os.path.join(req_dir, safe_name)

        try:
            file_size = await _save_upload_with_limit(file, dest_path, MAX_FILE_SIZE)
        except ValueError as exc:
            if str(exc) == "FILE_TOO_LARGE":
                flash(request, f"{file.filename}: превышен лимит 50 Мб на файл, не загружен.", "error")
                db.rollback()
                return RedirectResponse(f"/requests/{request_id}", status_code=303)
            raise

        extension = Path(file.filename).suffix.lower()
        try:
            mime_ok = _is_actual_mime_allowed(dest_path, extension)
        except Exception:
            mime_ok = False
        if not mime_ok:
            os.remove(dest_path)
            flash(request, "Фактическое содержимое файла не соответствует его расширению.", "error")
            db.rollback()
            return RedirectResponse(f"/requests/{request_id}", status_code=303)

        db.add(RequestDocument(
            request_id=request_id,
            comment_id=comment.id,
            file_name=file.filename,
            storage_path=dest_path,
            file_size_bytes=file_size,
            uploaded_by_id=user.id,
        ))

    db.commit()
    return RedirectResponse(f"/requests/{request_id}", status_code=303)


@app.post("/requests/{request_id}/documents")
async def action_upload_document(
    request: Request,
    request_id: int,
    document_type_code: str = Form(...),
    file: UploadFile = None,
    db: Session = Depends(get_db),
):
    user = require_login(request, db)
    if not user:
        return RedirectResponse("/login")

    # Блокируем строку заявки на время проверки лимитов и создания документа —
    # без этого два параллельных upload могут оба пройти проверку общего лимита
    # до того, как любой из них закоммитится, и вместе превысить 500 Мб.
    req = db.query(RequestModel).filter(RequestModel.id == request_id).with_for_update().first()
    if not req:
        return RedirectResponse("/requests")
    if req.executor_id != user.id:
        flash(request, "Загружать документы может только назначенный Исполнитель.", "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)
    if req.status not in (RequestStatus.IN_PROGRESS, RequestStatus.AWAITING_CUSTOMER_CONFIRMATION, RequestStatus.DOCUMENT_CHECK):
        flash(request, "Загрузка документов недоступна в текущем статусе заявки.", "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)

    doc_type = db.get(DocumentType, document_type_code)
    if not doc_type:
        flash(request, "Неизвестный тип документа.", "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)
    if doc_type.category != document_category_for_request(req):
        flash(request, "Этот тип документа не относится к данной заявке.", "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)

    is_valid, validation_error = _validate_uploaded_file(file)
    if not is_valid:
        flash(request, validation_error or "Недопустимый файл.", "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)

    if len(req.documents) >= MAX_FILES:
        flash(request, f"{file.filename}: превышен лимит {MAX_FILES} файлов, не загружен.", "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)

    existing_total = sum(d.file_size_bytes for d in req.documents)
    if existing_total >= MAX_TOTAL_SIZE:
        flash(request, f"{file.filename}: превышен общий лимит 500 Мб на заявку, не загружен.", "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)

    req_dir = os.path.join(UPLOAD_DIR, str(request_id))
    os.makedirs(req_dir, exist_ok=True)
    safe_name = _stored_filename(file.filename)
    dest_path = os.path.join(req_dir, safe_name)

    try:
        file_size = await _save_upload_with_limit(file, dest_path, MAX_FILE_SIZE)
    except ValueError as exc:
        if str(exc) == "FILE_TOO_LARGE":
            flash(request, f"{file.filename}: превышен лимит 50 Мб на файл, не загружен.", "error")
            return RedirectResponse(f"/requests/{request_id}", status_code=303)
        raise

    if existing_total + file_size > MAX_TOTAL_SIZE:
        os.remove(dest_path)
        flash(request, f"{file.filename}: превышен общий лимит 500 Мб на заявку, не загружен.", "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)

    extension = Path(file.filename).suffix.lower()
    try:
        mime_ok = _is_actual_mime_allowed(dest_path, extension)
    except Exception:
        mime_ok = False
    if not mime_ok:
        os.remove(dest_path)
        flash(request, "Фактическое содержимое файла не соответствует его расширению.", "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)

    # Запись документа: file_size_bytes всегда берётся из фактически
    # сохранённого на диск размера (file_size), а не из заявленного клиентом.
    db.add(
        RequestDocument(
            request_id=request_id,
            document_type_code=document_type_code,
            file_name=file.filename,
            storage_path=dest_path,
            file_size_bytes=file_size,
            uploaded_by_id=user.id,
        )
    )
    db.commit()
    flash(request, "Документ загружен.")
    return RedirectResponse(f"/requests/{request_id}", status_code=303)


# --- Delegation management ---


def _require_rukovoditel(request: Request, db: Session) -> User | None:
    """Строгая проверка «только Руководитель» — для управления делегированием
    и прочих действий, которые Исполнителю недоступны."""
    user = require_login(request, db)
    if not user or user.role != UserRole.RUKOVODITEL:
        flash(request, "Доступно только Руководителю.", "error")
        return None
    return user


def _require_analytics_access(request: Request, db: Session) -> User | None:
    """Доступ к разделам «Отчёты», «Аудит» и «Настройки»: Руководитель,
    действующий делегат его полномочий и Исполнитель (Заказчику — закрыто)."""
    user = require_login(request, db)
    if not user or user.role not in (UserRole.RUKOVODITEL, UserRole.ISPOLNITEL):
        flash(request, "Доступно Руководителю и Исполнителям.", "error")
        return None
    return user


@app.get("/agents")
def agents_list(request: Request, db: Session = Depends(get_db)):
    """БР-131: отдельный раздел — список агентов с итогом по валютному контролю
    (не часть общего CRUD-реестра /settings/references/agents, который остаётся
    местом редактирования полей агента; здесь — только просмотр и аналитика)."""
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")
    agents = db.query(Agent).order_by(Agent.name, Agent.code).all()
    rows = []
    for a in agents:
        triggered = any(
            not c.currency_control_registered and agent_analytics.get_contract_paid_commission_rub(db, c.id)[0] >= agent_analytics.THRESHOLD_PAID
            for c in a.contracts
        )
        rows.append({"agent": a, "contracts_count": len(a.contracts), "triggered": triggered})
    return render(request, "agents_list.html", db, rows=rows)


@app.get("/agents/{agent_id}")
def agent_detail(request: Request, agent_id: int, db: Session = Depends(get_db)):
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")
    agent = db.get(Agent, agent_id)
    if not agent:
        return RedirectResponse("/agents")
    contracts = []
    # Итоги по агенту в целом — сумма по всем его договорам. Нужны, чтобы
    # отчёт отвечал на вопрос «сколько прошло через агента», а не только
    # «сколько по каждому договору».
    agent_totals = {
        "turnover_rub": Decimal("0"),
        "with_vat": Decimal("0"),
        "without_vat": Decimal("0"),
        "unspecified": Decimal("0"),
        "paid_rub": Decimal("0"),
        "by_currency": {},
        "incomplete": False,
    }
    for c in agent.contracts:
        turnover = agent_analytics.get_contract_turnover(db, c.id)
        commissions = agent_analytics.get_contract_commissions(db, c.id)
        paid, incomplete = agent_analytics.get_contract_paid_commission_rub(db, c.id)
        contracts.append({
            "contract": c,
            "turnover": turnover,
            "commissions": commissions,
            "paid_rub": paid,
            "incomplete": incomplete,
            "threshold_paid_hit": paid >= agent_analytics.THRESHOLD_PAID,
        })
        agent_totals["turnover_rub"] += turnover["total_rub"]
        agent_totals["with_vat"] += commissions["with_vat_rub"]
        agent_totals["without_vat"] += commissions["without_vat_rub"]
        agent_totals["unspecified"] += commissions["unspecified_rub"]
        agent_totals["paid_rub"] += paid
        agent_totals["incomplete"] = agent_totals["incomplete"] or turnover["incomplete"]
        for code, amount in turnover["by_currency"].items():
            agent_totals["by_currency"][code] = agent_totals["by_currency"].get(code, Decimal("0")) + amount
    principals = (
        db.query(User)
        .filter(User.role == UserRole.ZAKAZCHIK, User.is_active.is_(True))
        .order_by(User.full_name)
        .all()
    )
    return render(request, "agent_detail.html", db, agent=agent, contracts=contracts,
                  principals=principals, totals=agent_totals)


@app.post("/agents/{agent_id}/contracts")
def add_agent_contract(
    request: Request, agent_id: int, db: Session = Depends(get_db),
    number: str = Form(...), start_date: str = Form(...), end_date: str = Form(""),
    principal_id: str = Form(""),
):
    """Договоры заводятся прямо на карточке агента — это вложенный список,
    общий CRUD-реестр справочников не рассчитан на такую структуру."""
    user = _require_rukovoditel(request, db)
    if not user:
        return RedirectResponse(f"/agents/{agent_id}", status_code=303)
    agent = db.get(Agent, agent_id)
    if not agent:
        return RedirectResponse("/agents")
    if not number.strip():
        flash(request, "Укажите номер договора.", "error")
        return RedirectResponse(f"/agents/{agent_id}", status_code=303)
    try:
        start = date.fromisoformat(start_date)
    except ValueError:
        flash(request, "Некорректная дата начала договора.", "error")
        return RedirectResponse(f"/agents/{agent_id}", status_code=303)
    end = date.fromisoformat(end_date) if end_date else None
    principal = db.get(User, int(principal_id)) if principal_id.strip().isdigit() else None
    if principal is not None and principal.role != UserRole.ZAKAZCHIK:
        principal = None  # принципалом может быть только заказчик
    contract = AgentContract(
        agent_id=agent.id, number=number.strip(), start_date=start, end_date=end,
        principal_id=principal.id if principal else None,
    )
    db.add(contract)
    db.add(AuditLog(
        entity_type="agent_contract", entity_id=agent.id, user_id=user.id,
        action_type=AuditActionType.REFERENCE_CREATED,
        new_value=f"agent={agent.code}; number={number.strip()}; principal={principal.full_name if principal else '—'}",
    ))
    db.commit()
    flash(request, f"Договор {number.strip()} добавлен.")
    return RedirectResponse(f"/agents/{agent_id}", status_code=303)


@app.post("/agents/{agent_id}/contracts/{contract_id}/toggle_currency_control")
def toggle_contract_currency_control(request: Request, agent_id: int, contract_id: int, db: Session = Depends(get_db)):
    """БР-131: поставить/снять отметку о постановке договора на валютный
    контроль. Только Руководитель — это комплаенс-решение, не рабочее действие
    по заявке (в отличие от БР-055, где решение по документу доверено Исполнителю)."""
    user = _require_rukovoditel(request, db)
    if not user:
        return RedirectResponse(f"/agents/{agent_id}", status_code=303)
    contract = db.get(AgentContract, contract_id)
    if not contract or contract.agent_id != agent_id:
        return RedirectResponse(f"/agents/{agent_id}")
    old = contract.currency_control_registered
    contract.currency_control_registered = not old
    db.add(AuditLog(
        entity_type="agent_contract", entity_id=contract.id, user_id=user.id,
        action_type=AuditActionType.REFERENCE_UPDATED, field_name="currency_control_registered",
        old_value=str(old), new_value=str(not old),
    ))
    db.commit()
    flash(request, f"Договор {contract.number}: валютный контроль {'поставлен' if not old else 'снят'}.")
    return RedirectResponse(f"/agents/{agent_id}", status_code=303)


@app.get("/delegations")
def delegations_list(request: Request, db: Session = Depends(get_db)):
    user = _require_rukovoditel(request, db)
    if not user:
        return RedirectResponse("/requests")
    delegations = db.query(Delegation).order_by(Delegation.id.desc()).all()
    executors = db.query(User).filter(
        User.role.in_([UserRole.ISPOLNITEL, UserRole.RUKOVODITEL]),
        User.is_active.is_(True),
    ).order_by(User.full_name).all()
    return render(request, "delegations.html", db, delegations=delegations, executors=executors, current_date=date.today())


@app.post("/delegations/new")
def delegation_create(
    request: Request,
    delegate_id: int = Form(...),
    start_date: str = Form(...),
    end_date: str = Form(...),
    reason: str = Form(""),
    db: Session = Depends(get_db),
):
    user = _require_rukovoditel(request, db)
    if not user:
        return RedirectResponse("/delegations")

    # BR-030: одновременно может быть только одно активное делегирование
    today = date.today()
    active = (
        db.query(Delegation)
        .filter(
            Delegation.start_date <= today,
            Delegation.end_date >= today,
            Delegation.revoked_at.is_(None),
        )
        .first()
    )
    if active:
        flash(request, "Уже есть активное делегирование. Отзовите его перед созданием нового.", "error")
        return RedirectResponse("/delegations", status_code=303)

    delegate = db.get(User, delegate_id)
    if not delegate or not delegate.is_active:
        flash(request, "Исполнитель не найден или неактивен.", "error")
        return RedirectResponse("/delegations", status_code=303)

    start = date.fromisoformat(start_date)
    end = date.fromisoformat(end_date)
    if start > end:
        flash(request, "Дата начала не может быть позже даты окончания.", "error")
        return RedirectResponse("/delegations", status_code=303)

    delegation = Delegation(
        delegator_id=user.id,
        delegate_id=delegate_id,
        start_date=start,
        end_date=end,
        reason=reason or None,
    )
    db.add(delegation)
    db.flush()
    db.add(AuditLog(entity_type="delegation", entity_id=delegation.id, user_id=user.id, action_type=AuditActionType.DELEGATION_STARTED))
    db.commit()
    flash(request, f"Делегирование создано для {delegate.full_name}.")
    return RedirectResponse("/delegations", status_code=303)


@app.post("/delegations/{delegation_id}/revoke")
def delegation_revoke(request: Request, delegation_id: int, db: Session = Depends(get_db)):
    user = _require_rukovoditel(request, db)
    if not user:
        return RedirectResponse("/delegations")

    delegation = db.get(Delegation, delegation_id)
    if not delegation:
        flash(request, "Делегирование не найдено.", "error")
        return RedirectResponse("/delegations", status_code=303)
    if delegation.delegator_id != user.id:
        flash(request, "Отозвать можно только собственное делегирование.", "error")
        return RedirectResponse("/delegations", status_code=303)
    if delegation.revoked_at is not None:
        flash(request, "Делегирование уже отозвано.", "error")
        return RedirectResponse("/delegations", status_code=303)

    delegation.revoked_at = datetime.now(timezone.utc)
    db.add(AuditLog(entity_type="delegation", entity_id=delegation.id, user_id=user.id, action_type=AuditActionType.DELEGATION_REVOKED))
    db.commit()
    flash(request, "Делегирование отозвано.")
    return RedirectResponse("/delegations", status_code=303)


# --- Document requirement overrides ---


@app.post("/requests/{request_id}/document_requirements/{doc_type_code}/toggle")
def toggle_document_requirement(request: Request, request_id: int, doc_type_code: str, db: Session = Depends(get_db)):
    user = _require_rukovoditel(request, db)
    if not user:
        return RedirectResponse(f"/requests/{request_id}", status_code=303)

    req = db.get(RequestModel, request_id)
    if not req:
        flash(request, "Заявка не найдена.", "error")
        return RedirectResponse("/requests", status_code=303)
    if req.status not in (RequestStatus.IN_PROGRESS, RequestStatus.AWAITING_CUSTOMER_CONFIRMATION, RequestStatus.DOCUMENT_CHECK):
        flash(request, "Изменять требования можно только для заявки в работе.", "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)

    doc_type = db.get(DocumentType, doc_type_code)
    if not doc_type:
        flash(request, "Тип документа не найден.", "error")
        return RedirectResponse(f"/requests/{request_id}", status_code=303)

    existing = db.query(RequestDocumentRequirement).filter(
        RequestDocumentRequirement.request_id == request_id,
        RequestDocumentRequirement.document_type_code == doc_type_code,
    ).first()

    if existing:
        current_required = existing.is_required_override
        if current_required:
            db.delete(existing)
            new_status = "необязателен"
        else:
            existing.is_required_override = True
            new_status = "обязателен"
    else:
        db.add(RequestDocumentRequirement(
            request_id=request_id,
            document_type_code=doc_type_code,
            is_required_override=not doc_type.is_required_default,
        ))
        new_status = "необязателен" if doc_type.is_required_default else "обязателен"

    db.commit()
    flash(request, f"Требование для {doc_type_code} изменено: {new_status}.")
    return RedirectResponse(f"/requests/{request_id}", status_code=303)


# --- Audit log ---


@app.get("/audit")
def audit_log_view(request: Request, db: Session = Depends(get_db)):
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")
    entries = db.query(AuditLog).order_by(AuditLog.id.desc()).limit(200).all()
    return render(request, "audit.html", db, entries=entries)


# --- Отчётность (BR-090): количество заявок за период ---


@app.get("/reports")
def reports_view(
    request: Request,
    db: Session = Depends(get_db),
    date_from: str = "",
    date_to: str = "",
    request_type: str = "",
    status: str = "",
):
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")

    frm = date.fromisoformat(date_from) if date_from else None
    to = date.fromisoformat(date_to) if date_to else None
    if frm and to and frm > to:
        flash(request, "Дата начала не может быть позже даты окончания.", "error")
        frm = to = None

    data = request_counts_report(
        db,
        date_from=frm,
        date_to=to,
        request_type=request_type or None,
        status=status or None,
    )
    return render(
        request,
        "reports/report_counts.html",
        db,
        data=data,
        date_from=date_from,
        date_to=date_to,
        request_type=request_type,
        status=status,
        request_types=[t.value for t in RequestType],
        statuses=list(_STATUS_RU.keys()),
        status_ru=_STATUS_RU.get,
        type_ru={"payment": "Платёж", "purchase": "Закупка", "consultation": "Консультация"},
    )


@app.get("/reports/sums")
def reports_sums_view(
    request: Request,
    db: Session = Depends(get_db),
    date_from: str = "",
    date_to: str = "",
    currency_id: str = "",
):
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")

    frm = date.fromisoformat(date_from) if date_from else None
    to = date.fromisoformat(date_to) if date_to else None
    if frm and to and frm > to:
        flash(request, "Дата начала не может быть позже даты окончания.", "error")
        frm = to = None

    data = payment_sums_report(
        db,
        date_from=frm,
        date_to=to,
        currency_id=int(currency_id) if currency_id else None,
    )
    return render(
        request,
        "reports/report_sums.html",
        db,
        data=data,
        date_from=date_from,
        date_to=date_to,
        currency_id=currency_id,
        currencies=db.query(Currency).order_by(Currency.code).all(),
    )


@app.get("/reports/overdue")
def reports_overdue_view(
    request: Request,
    db: Session = Depends(get_db),
    request_type: str = "",
):
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")

    overdue = overdue_requests_report(db, request_type=request_type or None)
    return render(
        request,
        "reports/report_overdue.html",
        db,
        overdue=overdue,
        today=date.today(),
        request_type=request_type,
        request_types=[t.value for t in RequestType],
        type_ru={"payment": "Платёж", "purchase": "Закупка", "consultation": "Консультация"},
    )


@app.get("/reports/sla")
def reports_sla_view(
    request: Request,
    db: Session = Depends(get_db),
    date_from: str = "",
    date_to: str = "",
):
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")

    frm = date.fromisoformat(date_from) if date_from else None
    to = date.fromisoformat(date_to) if date_to else None
    if frm and to and frm > to:
        flash(request, "Дата начала не может быть позже даты окончания.", "error")
        frm = to = None

    data = sla_report(db, date_from=frm, date_to=to)
    return render(
        request,
        "reports/report_sla.html",
        db,
        data=data,
        date_from=date_from,
        date_to=date_to,
        type_ru={"payment": "Платёж", "purchase": "Закупка", "consultation": "Консультация"},
    )


@app.get("/reports/clarification")
def reports_clarification_view(
    request: Request,
    db: Session = Depends(get_db),
    date_from: str = "",
    date_to: str = "",
):
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")

    frm = date.fromisoformat(date_from) if date_from else None
    to = date.fromisoformat(date_to) if date_to else None
    if frm and to and frm > to:
        flash(request, "Дата начала не может быть позже даты окончания.", "error")
        frm = to = None

    data = clarification_report(db, date_from=frm, date_to=to)
    return render(
        request,
        "reports/report_clarification.html",
        db,
        data=data,
        date_from=date_from,
        date_to=date_to,
    )


@app.get("/settings")
def settings_view(request: Request, db: Session = Depends(get_db)):
    """Раздел «Настройки» — администрирование (справочники и т.п.)."""
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")
    return render(request, "settings/settings.html", db)


# --- Администрирование справочников (vault: «Администрирование справочников») ---


def _audit_reference(db: Session, user: User, action, spec, obj, field_name=None,
                     old_value=None, new_value=None) -> None:
    """Запись изменения справочника в аудит. entity_id — числовой, поэтому для
    справочников с текстовым ключом (document_types) кладём 0, а сам ключ
    сохраняем в field_name — иначе после удаления записи её не опознать."""
    pk = refs.get_pk_value(spec, obj)
    try:
        entity_id = int(pk)
    except (TypeError, ValueError):
        entity_id = 0
        field_name = pk if field_name is None else f"{pk}.{field_name}"
    db.add(AuditLog(
        entity_type=f"reference:{spec.key}",
        entity_id=entity_id,
        user_id=user.id,
        action_type=action,
        field_name=field_name,
        old_value=old_value,
        new_value=new_value,
    ))


@app.get("/settings/references")
def settings_references_list(request: Request, db: Session = Depends(get_db)):
    """Экран 1: список справочников с количеством записей (без содержимого)."""
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")
    items = []
    for spec in refs.REFERENCE_REGISTRY.values():
        # справочники уровня «выдача прав» (пользователи) Исполнителю не показываем
        if spec.rukovoditel_only and user.role != UserRole.RUKOVODITEL:
            continue
        items.append({
            "spec": spec,
            "count": db.query(spec.model).count(),
        })
    return render(request, "settings/references.html", db, items=items)


@app.get("/settings/references/{key}")
def settings_reference_view(request: Request, key: str, db: Session = Depends(get_db)):
    """Экран 2: записи одного справочника + добавление/правка/удаление/CSV."""
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")
    spec = refs.get_spec(key)
    if not spec:
        flash(request, "Неизвестный справочник.", "error")
        return RedirectResponse("/settings/references", status_code=303)
    if spec.rukovoditel_only and user.role != UserRole.RUKOVODITEL:
        flash(request, "Раздел доступен только Руководителю.", "error")
        return RedirectResponse("/settings/references", status_code=303)

    objects = refs.list_objects(db, spec)
    rows = []
    for obj in objects:
        rows.append({
            "obj": obj,
            "pk": refs.get_pk_value(spec, obj),
            "head": refs.describe_object(spec, obj),
            "cells": [(f.label, refs.display_value(obj, f), f.type) for f in spec.fields],
            "used_in": refs.usage_count(db, spec, obj),
        })
    return render(
        request, "settings/reference_detail.html", db,
        spec=spec, rows=rows, is_rukovoditel=user.role == UserRole.RUKOVODITEL,
    )


@app.get("/settings/references/{key}/new")
def settings_reference_new_form(request: Request, key: str, db: Session = Depends(get_db)):
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")
    spec = refs.get_spec(key)
    if not spec:
        return RedirectResponse("/settings/references", status_code=303)
    if spec.rukovoditel_only and user.role != UserRole.RUKOVODITEL:
        flash(request, "Раздел доступен только Руководителю.", "error")
        return RedirectResponse("/settings/references", status_code=303)
    # новые записи создаются активными: чекбокс «Активен» в пустой форме иначе
    # оказался бы снят, и запись сразу была бы нерабочей
    form = {f.name: f.default for f in spec.fields if f.default is not None}
    return render(request, "settings/reference_form.html", db, spec=spec, obj=None, form=form, errors=[])


@app.post("/settings/references/{key}/create")
async def settings_reference_create(request: Request, key: str, db: Session = Depends(get_db)):
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")
    spec = refs.get_spec(key)
    if not spec:
        return RedirectResponse("/settings/references", status_code=303)
    if spec.rukovoditel_only and user.role != UserRole.RUKOVODITEL:
        flash(request, "Раздел доступен только Руководителю.", "error")
        return RedirectResponse(f"/settings/references/{key}", status_code=303)

    form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
    result = refs.validate_form(spec, form, existing=None)
    errors = list(result.errors) + refs.check_unique(db, spec, result.values, existing=None)
    if errors:
        return render(request, "settings/reference_form.html", db,
                      spec=spec, obj=None, form=form, errors=errors, status_code=400)

    stored, virtual = refs.split_values(spec, result.values)
    obj = spec.model(**stored)
    db.add(obj)
    try:
        db.flush()
        if virtual:
            refs.apply_virtual(db, spec, obj, virtual)
            db.flush()
    except Exception:
        db.rollback()
        return render(request, "settings/reference_form.html", db, spec=spec, obj=None, form=form,
                      errors=["Не удалось сохранить запись: возможно, значение уже существует."],
                      status_code=400)

    _audit_reference(db, user, AuditActionType.REFERENCE_CREATED, spec, obj,
                     new_value=refs.describe_object(spec, obj))
    db.commit()
    flash(request, f"Запись «{refs.describe_object(spec, obj)}» добавлена в справочник «{spec.label}».")
    return RedirectResponse(f"/settings/references/{key}", status_code=303)


@app.get("/settings/references/{key}/{pk}/edit")
def settings_reference_edit_form(request: Request, key: str, pk: str, db: Session = Depends(get_db)):
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")
    spec = refs.get_spec(key)
    if spec and spec.rukovoditel_only and user.role != UserRole.RUKOVODITEL:
        flash(request, "Раздел доступен только Руководителю.", "error")
        return RedirectResponse("/settings/references", status_code=303)
    obj = refs.find_object(db, spec, pk) if spec else None
    if not spec or not obj:
        flash(request, "Запись не найдена.", "error")
        return RedirectResponse("/settings/references", status_code=303)
    # значения для формы: у виртуальных полей берём «сырое» значение, чтобы
    # <input type="date"> получил ГГГГ-ММ-ДД, а чекбокс — bool, а не текст «да»
    form = {f.name: refs.field_value(obj, f) for f in spec.fields}
    return render(request, "settings/reference_form.html", db, spec=spec, obj=obj, form=form, errors=[])


@app.post("/settings/references/{key}/{pk}/update")
async def settings_reference_update(request: Request, key: str, pk: str, db: Session = Depends(get_db)):
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")
    spec = refs.get_spec(key)
    obj = refs.find_object(db, spec, pk) if spec else None
    if not spec or not obj:
        flash(request, "Запись не найдена.", "error")
        return RedirectResponse("/settings/references", status_code=303)

    if spec.rukovoditel_only and user.role != UserRole.RUKOVODITEL:
        flash(request, "Раздел доступен только Руководителю.", "error")
        return RedirectResponse(f"/settings/references/{key}", status_code=303)

    form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
    result = refs.validate_form(spec, form, existing=obj)
    errors = list(result.errors) + refs.check_unique(db, spec, result.values, existing=obj)
    if spec.guard_update:
        guard_error = spec.guard_update(db, obj, user, result.values)
        if guard_error:
            errors.append(guard_error)
    if errors:
        return render(request, "settings/reference_form.html", db, spec=spec, obj=obj, form=form,
                      errors=errors, status_code=400)

    stored, virtual = refs.split_values(spec, result.values)

    changes = []
    for name, new_value in stored.items():
        old_value = getattr(obj, name)
        # enum приходит строкой — сравниваем по значению
        comparable_old = getattr(old_value, "value", old_value)
        if comparable_old == new_value:
            continue
        setattr(obj, name, new_value)
        changes.append((name, comparable_old, new_value))
        _audit_reference(db, user, AuditActionType.REFERENCE_UPDATED, spec, obj,
                         field_name=name, old_value=str(comparable_old), new_value=str(new_value))

    # виртуальные поля пишутся в связанную сущность (например в договор агента)
    virtual_changes, created = refs.apply_virtual(db, spec, obj, virtual)
    for name, old_value, new_value in virtual_changes:
        changes.append((name, old_value, new_value))
        _audit_reference(db, user, AuditActionType.REFERENCE_UPDATED, spec, obj,
                         field_name=name, old_value=old_value, new_value=new_value)

    if changes:
        db.commit()
        message = f"Запись «{refs.describe_object(spec, obj)}» обновлена (полей изменено: {len(changes)})."
        if created:
            # связанная запись появилась как следствие правки — говорим прямо
            message += (f" Дополнительно создана связанная запись (договор с номером «—»),"
                        f" чтобы сохранить: {', '.join(created)}. Проверьте её на карточке агента.")
        flash(request, message)
    else:
        flash(request, "Изменений нет.")
    return RedirectResponse(f"/settings/references/{key}", status_code=303)


def _delete_reference_object(db: Session, user: User, spec, obj) -> tuple[bool, str]:
    """Удаление одной записи с защитой от использования. Возвращает (удалено, сообщение)."""
    name = refs.describe_object(spec, obj)
    if spec.guard_delete:
        blocked = spec.guard_delete(db, obj, user)
        if blocked:
            return False, blocked
    used = refs.usage_count(db, spec, obj)
    if used:
        if spec.deactivate_field:
            setattr(obj, spec.deactivate_field, False)
            db.commit()
            return False, (f"«{name}» используется в {used} {spec.usage_label} — удаление запрещено, "
                           f"запись деактивирована.")
        return False, f"«{name}» используется в {used} {spec.usage_label} — удаление запрещено."
    _audit_reference(db, user, AuditActionType.REFERENCE_DELETED, spec, obj,
                     old_value=refs.describe_object(spec, obj))
    db.delete(obj)
    db.commit()
    return True, f"«{name}» удалено."


@app.post("/settings/references/{key}/{pk}/delete")
def settings_reference_delete(request: Request, key: str, pk: str, db: Session = Depends(get_db)):
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")
    spec = refs.get_spec(key)
    if spec and spec.rukovoditel_only and user.role != UserRole.RUKOVODITEL:
        flash(request, "Раздел доступен только Руководителю.", "error")
        return RedirectResponse("/settings/references", status_code=303)
    obj = refs.find_object(db, spec, pk) if spec else None
    if not spec or not obj:
        flash(request, "Запись не найдена.", "error")
        return RedirectResponse("/settings/references", status_code=303)

    deleted, message = _delete_reference_object(db, user, spec, obj)
    flash(request, message, "info" if deleted else "error")
    return RedirectResponse(f"/settings/references/{key}", status_code=303)


@app.post("/settings/references/{key}/bulk_delete")
async def settings_reference_bulk_delete(request: Request, key: str, db: Session = Depends(get_db)):
    """Массовое удаление: транзакционно. Занятые записи не удаляются и перечисляются
    в сообщении (выбран «мягкий» вариант из ТЗ — удалить всё, что можно)."""
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")
    spec = refs.get_spec(key)
    if not spec:
        return RedirectResponse("/settings/references", status_code=303)
    if spec.rukovoditel_only and user.role != UserRole.RUKOVODITEL:
        flash(request, "Раздел доступен только Руководителю.", "error")
        return RedirectResponse("/settings/references", status_code=303)

    form = await request.form()
    raw_ids = [v for v in form.getlist("ids") if isinstance(v, str)]
    deleted, blocked, deactivated = [], [], []
    for raw in raw_ids:
        obj = refs.find_object(db, spec, raw)
        if not obj:
            continue
        name = refs.describe_object(spec, obj)
        used = refs.usage_count(db, spec, obj)
        if used:
            if spec.deactivate_field:
                setattr(obj, spec.deactivate_field, False)
                deactivated.append(name)
            else:
                blocked.append(f"{name} ({used})")
            continue
        _audit_reference(db, user, AuditActionType.REFERENCE_DELETED, spec, obj, old_value=name)
        db.delete(obj)
        deleted.append(name)

    db.commit()
    if deleted:
        flash(request, f"Удалено записей: {len(deleted)} ({', '.join(deleted)}).")
    if deactivated:
        flash(request, "Деактивированы (используются в заявках): " + ", ".join(deactivated) + ".", "error")
    if blocked:
        flash(request, "Не удалены, так как используются: " + ", ".join(blocked) + ".", "error")
    if not (deleted or deactivated or blocked):
        flash(request, "Ничего не выбрано.", "error")
    return RedirectResponse(f"/settings/references/{key}", status_code=303)


@app.get("/settings/import")
def settings_import_view(request: Request, db: Session = Depends(get_db), reference: str = ""):
    """Импорт CSV. Параметр ?reference=<ключ> предвыбирает справочник — по этой
    ссылке приходит кнопка «CSV» со страницы конкретного справочника."""
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")
    preselected = reference if reference in import_refs.IMPORTERS else ""
    return render(request, "settings/import.html", db, preselected=preselected)


@app.post("/settings/import")
async def settings_import_submit(
    request: Request,
    db: Session = Depends(get_db),
    reference: str = Form(...),
    file: UploadFile = File(None),
):
    user = _require_analytics_access(request, db)
    if not user:
        return RedirectResponse("/requests")

    if reference not in import_refs.IMPORTERS:
        flash(request, "Неизвестный справочник.", "error")
        return RedirectResponse("/settings/import", status_code=303)
    if not file or not file.filename:
        flash(request, "Выберите файл CSV.", "error")
        return RedirectResponse("/settings/import", status_code=303)
    if not file.filename.lower().endswith(".csv"):
        flash(request, "Поддерживается только CSV.", "error")
        return RedirectResponse("/settings/import", status_code=303)

    content = await file.read()
    if not content:
        flash(request, "Файл пуст.", "error")
        return RedirectResponse("/settings/import", status_code=303)

    try:
        from io import BytesIO

        result = import_refs.IMPORTERS[reference](db, BytesIO(content))
    except ImportError_ as e:
        flash(request, str(e), "error")
        return RedirectResponse("/settings/import", status_code=303)

    # Аудит импорта справочника
    db.add(
        AuditLog(
            entity_type="reference",
            entity_id=0,
            user_id=user.id,
            action_type=AuditActionType.REFERENCE_IMPORTED,
            field_name=reference,
            new_value=f"добавлено {result['added']}, обновлено {result['updated']}, пропущено {result['skipped']}",
        )
    )
    db.commit()

    flash(request, f"Импорт «{reference}»: добавлено {result['added']}, обновлено {result['updated']}, пропущено {result['skipped']}.")
    return RedirectResponse("/settings/import", status_code=303)

"""Аутентификация по паролю (заменяет прежний выбор пользователя из списка
на /login — см. AGENTS.md, где это прямо названо MVP-заглушкой) и защита
от перебора пароля.

Хеширование — argon2id (argon2-cffi), текущая рекомендация OWASP для новых
систем (устойчивее bcrypt к атакам на GPU/ASIC за счёт требовательности
к памяти, не только к процессору).

Блокировка после перебора — по паре (аккаунт, IP), не по аккаунту целиком.
Это сознательная правка после разбора: блокировка только по аккаунту
позволяла держать ЕДИНСТВЕННОГО Руководителя без доступа сколько угодно
долго — зная (или угадав по шаблону) его email, с любого IP, просто
повторяя по одной неверной попытке сразу после истечения очередной
блокировки. По паре аккаунт+IP: атакующий блокирует сам себя для этой
пары, а настоящий Руководитель, заходя с другого IP, атаки не замечает.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, InvalidHash
from sqlalchemy.orm import Session

from app.models.login_attempt import LoginAttempt

_hasher = PasswordHasher()

# Защита от перебора — МЯГКАЯ ЗАДЕРЖКА вместо длительной блокировки.
#
# Почему не блокировка. Топология этого сервера такова, что реальный IP
# клиента до приложения не доходит: xray (dokodemo-door) пересылает TCP с
# 127.0.0.1, nginx видит его как $remote_addr, и в итоге ВСЕ внешние
# пользователи выглядят для приложения как 127.0.0.1. Любая блокировка
# «по паре (аккаунт, IP)» в этих условиях вырождается в блокировку по
# аккаунту — то есть позволяет запереть единственного Руководителя (DoS),
# а заодно складывает опечатки разных людей в один счётчик.
#
# Задержка лишает перебор смысла, но никого не запирает: после каждой
# неудачной попытки (сверх первых FREE) ответ приходит медленнее. Потолок
# в MAX_DELAY_SECONDS держит задержку безопасной для пула потоков uvicorn
# (40 потоков × 2 с — деградация под флудом, но не остановка сервиса).
FREE_ATTEMPTS = 4
DELAY_STEPS_SECONDS = [0.5, 1.0, 1.5, 2.0]
MAX_DELAY_SECONDS = 2.0


def hash_password(plain: str) -> str:
    return _hasher.hash(plain)


def verify_password(plain: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, plain)
    except (VerifyMismatchError, InvalidHash):
        return False


def record_attempt(db: Session, user_id: int | None, ip: str | None, success: bool) -> None:
    db.add(LoginAttempt(user_id=user_id, ip=ip, success=success))


def _consecutive_failures(db: Session, user_id: int, ip: str | None) -> int:
    """Число неудачных попыток для этой пары (аккаунт, IP) подряд с момента
    последнего успешного входа с этого же IP (или с начала времён, если
    успешных входов с этого IP ещё не было)."""
    last_success = (
        db.query(LoginAttempt.created_at)
        .filter(LoginAttempt.user_id == user_id, LoginAttempt.ip == ip, LoginAttempt.success.is_(True))
        .order_by(LoginAttempt.created_at.desc())
        .first()
    )
    q = db.query(LoginAttempt).filter(
        LoginAttempt.user_id == user_id, LoginAttempt.ip == ip, LoginAttempt.success.is_(False)
    )
    if last_success:
        q = q.filter(LoginAttempt.created_at > last_success[0])
    return q.count()


def delay_seconds(db: Session, user_id: int | None, ip: str | None) -> float:
    """Сколько секунд «подержать» ответ на попытку входа.

    Считается по журналу (append-only), ничего не мутирует. Для несуществующего
    email (user_id=None) считаем по IP целиком — чтобы перебор по разным
    логинам с одного адреса тоже замедлялся.
    """
    if user_id is None:
        failures = (
            db.query(LoginAttempt)
            .filter(LoginAttempt.user_id.is_(None), LoginAttempt.ip == ip, LoginAttempt.success.is_(False))
            .count()
        )
    else:
        failures = _consecutive_failures(db, user_id, ip)
    over = failures - FREE_ATTEMPTS
    if over <= 0:
        return 0.0
    return min(DELAY_STEPS_SECONDS[min(over - 1, len(DELAY_STEPS_SECONDS) - 1)], MAX_DELAY_SECONDS)

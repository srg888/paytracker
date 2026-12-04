"""Аварийная разблокировка/сброс пароля с сервера (режим C).

Зачем: защита от перебора в этой системе — мягкая задержка (см.
app/services/auth.py), она никого не запирает надолго. Но остаются сценарии,
когда доступа нет вовсе:

  * пароль забыт, а войти под Руководителем некому — сбросить пароль через
    /settings/references/users может только Руководитель;
  * в системе ровно один Руководитель, и его учётку случайно деактивировали
    или сменили ей роль;
  * пользователь потерял пароль, а рядом никого с правами администратора.

Во всех этих случаях нужен путь «с сервера», не требующий входа в веб.

ЗАПУСК (внутри контейнера)

    docker compose exec web python -m scripts.unlock_account --list
    docker compose exec web python -m scripts.unlock_account --email a@b.c --new-password '...'
    docker compose exec web python -m scripts.unlock_account --email a@b.c --make-rukovoditel

Пароль НЕ передаётся аргументом в обычном режиме: если аргумент опущен,
скрипт спросит его через getpass (ввод не виден и не остаётся в истории
шелла). Аргумент --new-password оставлен для запуска из автоматизации, где
TTY нет; в этом случае он виден в истории — используйте осознанно.

Каждое действие пишется в аудит (FIELD_CHANGE по password_hash и/или role) с
пометкой, что это сделано с сервера, чтобы такие случаи были отличимы от
обычной работы через интерфейс.
"""
from __future__ import annotations

import argparse
import getpass
import sys

from app.db.session import SessionLocal
from app.models.audit_log import AuditLog
from app.models.enums import AuditActionType, UserRole
from app.models.user import User
from app.services.auth import hash_password


def _list_users(db) -> None:
    users = db.query(User).order_by(User.role, User.full_name).all()
    if not users:
        print("Пользователей нет.")
        return
    print(f"{'id':>4}  {'роль':<12} {'активен':<8} {'пароль':<10} email / ФИО")
    for u in users:
        has_pw = "задан" if u.password_hash else "НЕТ"
        active = "да" if u.is_active else "нет"
        print(f"{u.id:>4}  {u.role.value:<12} {active:<8} {has_pw:<10} {u.email} / {u.full_name}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list", action="store_true", help="показать пользователей и состояние паролей")
    parser.add_argument("--email", help="email учётной записи, которую чиним")
    parser.add_argument("--new-password", help="новый пароль (без TTY; иначе спросим скрыто)")
    parser.add_argument("--make-rukovoditel", action="store_true",
                        help="выдать роль Руководителя и активировать (аварийный случай)")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        if args.list or not args.email:
            _list_users(db)
            if not args.email:
                return

        target = db.query(User).filter(User.email == args.email.strip().lower()).first()
        if not target:
            print(f"Пользователь с email {args.email!r} не найден.", file=sys.stderr)
            sys.exit(1)

        changed: list[str] = []

        if args.make_rukovoditel:
            old_role = target.role.value
            target.role = UserRole.RUKOVODITEL
            target.is_active = True
            changed.append(f"role: {old_role} -> rukovoditel, is_active -> true")

        if args.new_password:
            password = args.new_password
        elif not args.make_rukovoditel or input("Задать новый пароль? [y/N]: ").strip().lower() == "y":
            password = getpass.getpass("Новый пароль (не короче 8 символов): ")
            if len(password) < 8:
                print("Слишком короткий, минимум 8 символов. Ничего не изменено.", file=sys.stderr)
                sys.exit(1)
            if password != getpass.getpass("Повторите пароль: "):
                print("Пароли не совпадают. Ничего не изменено.", file=sys.stderr)
                sys.exit(1)
        else:
            password = None

        if password:
            target.password_hash = hash_password(password)
            changed.append("password_hash: сброшен с сервера")

        if not changed:
            print("Ничего не изменено.")
            return

        db.add(AuditLog(
            entity_type="user", entity_id=target.id, user_id=target.id,
            action_type=AuditActionType.FIELD_CHANGE,
            field_name="unlock_account",
            new_value="; ".join(changed) + " (скрипт scripts/unlock_account.py)",
        ))
        db.commit()
        print(f"Готово для {target.email} ({target.full_name}):")
        for c in changed:
            print(f"  - {c}")
        print("Проверка: войдите на /login этим email и новым паролем.")
    finally:
        db.close()


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nПрервано, изменения не сохранены.")
        sys.exit(1)

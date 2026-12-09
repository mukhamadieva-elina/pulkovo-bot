import argparse
import json
import re
import secrets
import time
from pathlib import Path

from dotenv import dotenv_values, set_key

from .config import ROOT, Config
from .db import Database
from .importer import import_workbook
from .search import searcher


def main():
    parser=argparse.ArgumentParser(description="Управление базой VK-бота")
    sub=parser.add_subparsers(dest="command",required=True)
    sub.add_parser("init-config")
    sub.add_parser("migrate")
    sub.add_parser("purge")
    sub.add_parser("check-gigachat",help="Проверить авторизацию и список моделей без отправки переписки")
    sub.add_parser("reset-admin-password",help="Сбросить пароль admin на сервере и завершить сеансы")
    imp=sub.add_parser("import")
    imp.add_argument("file",type=Path)
    evaluate=sub.add_parser("evaluate")
    evaluate.add_argument("dataset",type=Path)
    evaluate.add_argument("--strategy",choices=["full","lexical","local"],default="full")
    evaluate.add_argument("--live",action="store_true",help="Отправить обезличенные тесты в GigaChat")
    args=parser.parse_args()
    if args.command=="init-config":
        path=ROOT/".env"
        path.touch(exist_ok=True)
        current=dotenv_values(path)
        defaults={"ADMIN_PASSWORD":secrets.token_urlsafe(18),"ADMIN_SECRET_KEY":secrets.token_hex(32),"DATABASE_URL":"postgresql://pulkovo@127.0.0.1:55432/pulkovo","APP_DATA_DIR":"data","ADMIN_PORT":"8080","GIGACHAT_MODEL":"GigaChat-2-Pro","ALLOW_EXTERNAL_USER_DATA":"false"}
        for key,value in defaults.items():
            if not current.get(key):
                set_key(path,key,value,quote_mode="always")
        path.chmod(0o600)
        print("Настройки созданы. Пароль находится в ADMIN_PASSWORD файла .env; значения секретов скрыты.")
        return
    config=Config.load()
    if args.command=='check-gigachat':
        from .ai import AIError, GigaChat
        try:
            payload=GigaChat(config).call('GET','/models')
        except AIError as exc:
            detail=f'HTTP {exc.http_status}' if exc.http_status else 'ошибка подключения или настроек'
            raise SystemExit('Не удалось проверить GigaChat: '+detail+'. Проверьте ключ, scope, сеть и сертификаты.') from None
        models=payload.get('data') if isinstance(payload,dict) else None
        if not isinstance(models,list):
            raise SystemExit('Неожиданный формат списка моделей GigaChat.')
        names=[m.get('id') for m in models if isinstance(m,dict)]
        names=[name for name in names if isinstance(name,str) and re.fullmatch(r'[A-Za-z0-9_.:/-]{1,100}',name)]
        print('Авторизация успешна. Доступные модели: '+(', '.join(names) or 'список пуст'))
        print('Тексты и изображения в модель не отправлялись.')
        return
    db=Database(config.database_url)
    if args.command=="migrate":
        for row in db.all("SELECT version FROM schema_migrations ORDER BY version"):
            print(row["version"])
    elif args.command=="reset-admin-password":
        from getpass import getpass
        from .auth import AdminAccount
        try:
            AdminAccount(db,config.admin_password).reset_password(getpass('Новый пароль: '),getpass('Повторите пароль: '))
        except ValueError as exc:
            raise SystemExit(str(exc))
        print('Пароль admin изменен. Все сеансы завершены.')
    elif args.command=="import":
        print(json.dumps(import_workbook(db,args.file.read_bytes(),args.file.name),ensure_ascii=False,indent=2))
    elif args.command=="purge":
        db.purge()
        print("Содержание старых обработанных сообщений очищено; агрегатные метаданные сохранены.")
    elif args.command=="evaluate":
        from .ai import GigaChat
        cards=db.cards(eligible=True)
        if not cards:
            raise SystemExit("Нет опубликованных карточек для оценки.")
        for card in cards:
            card["rendered_answer"]=db.render_answer(card)
        by_title={c["title"]:c["id"] for c in cards}
        retriever=searcher(args.strategy,db)
        ai=GigaChat(config) if args.live else None
        rows=[]
        for line in args.dataset.read_text().splitlines():
            if not line.strip():
                continue
            case=json.loads(line)
            expected=by_title.get(case.get("expected_title"))
            if case.get("expected_title") and expected is None:
                raise SystemExit("В тесте указана отсутствующая опубликованная карточка: " + case["expected_title"])
            start=time.monotonic()
            selected=retriever.select(case["text"],cards,int(db.setting("search_limit")))
            decision=ai.route(case["text"],selected,case.get('history')) if ai else None
            correct=None if not decision else (
                decision['action'] in (case['expected_action'] if isinstance(case['expected_action'],list) else [case['expected_action']])
                and (expected is None or decision.get('card_id')==expected)
                and ('expected_scope' not in case or decision.get('answer_scope')==case['expected_scope']))
            rows.append({"case":case.get("id",len(rows)+1),"candidate_count":len(selected),"retrieval_hit":None if expected is None else expected in {c["id"] for c in selected},"correct":correct,"decision":decision,"elapsed_ms":round((time.monotonic()-start)*1000)})
        print(json.dumps({"strategy":args.strategy,"live":args.live,"cases":rows,"correct":sum(r["correct"] is True for r in rows),"total":len(rows)},ensure_ascii=False,indent=2))


if __name__=="__main__":
    main()

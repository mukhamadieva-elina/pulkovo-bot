"""Запуск VK Long Poll. Админка запускается отдельно: python admin.py."""

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests
import vk_api
from vk_api.bot_longpoll import VkBotEventType, VkBotLongPoll

from pulkovo.ai import GigaChat
from pulkovo.config import Config
from pulkovo.consent import consent_configured
from pulkovo.db import Database
from pulkovo.engine import Engine
from pulkovo.vk_staff import StaffReplySync
from pulkovo.operator import OperatorInbox
from pulkovo.vk_incoming import IncomingSync, POLL_INTERVAL, receive_message
from pulkovo.profiles import ProfileSync
from pulkovo.feedback import Feedback
from pulkovo.sessions import expire_sessions
from pulkovo.vk_marks import ConversationMarkSync


class VKSession(requests.Session):
    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", (10, 30))
        return super().request(method, url, **kwargs)


def vk_session(config):
    return vk_api.VkApi(token=config.vk_token, session=VKSession())


class VKTransport:
    def __init__(self, config, db=None):
        self.api = vk_session(config).get_api()
        self.db=db

    def send(self, peer_id, text, keyboard, random_id):
        old=self.db.all('''SELECT c.request_id FROM feedback_prompts c JOIN requests r ON r.id=c.request_id
            WHERE r.peer_id=? AND r.random_id!=? AND c.keyboard_cleared_at IS NULL''',(peer_id,random_id)) if self.db else []
        inline=json.loads(keyboard).get('inline',False)
        clear=bool(old) and inline
        outgoing=json.dumps({'one_time':True,'buttons':[]}) if clear else keyboard
        ident=self.api.messages.send(peer_id=peer_id,message=text,keyboard=outgoing,random_id=random_id,payload=json.dumps({'pulkovo_bot':random_id}))
        if clear:
            # Clear the reply keyboard with the answer itself, then restore its inline links.
            # Retrying uses the same random_id and edits that same message.
            try:
                if type(ident) is not int or ident<=0:
                    raise RuntimeError('VK did not return a message ID for keyboard update')
                if self.api.messages.edit(peer_id=peer_id,message_id=ident,message=text,keyboard=keyboard)!=1:
                    raise RuntimeError('VK did not confirm keyboard update')
            except Exception:
                # The answer is already delivered; links remain clickable in its text.
                # A decorative keyboard failure must never re-send it or create a ticket.
                logging.warning('Ответ отправлен, но не удалось добавить inline-кнопки после очистки клавиатуры.')
        for row in old:
            self.db.execute('UPDATE feedback_prompts SET keyboard_cleared_at=? WHERE request_id=?',
                            (time.time(),row['request_id']))
        return ident

    def mark_human(self, peer_id):
        try:
            # Importance follows database ownership through ConversationMarkSync.
            # Do not let a delayed delivery re-add it after return to the bot.
            self.api.messages.markAsAnsweredConversation(peer_id=peer_id,answered=0)
        except Exception:
            logging.warning("Метка VK не установлена; обращение сохранено в очереди админки.")


def main():
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    config = Config.load()
    if not config.vk_token or not config.group_id:
        raise SystemExit("Заполните VK_TOKEN и VK_GROUP_ID в .env")
    db = Database(config.database_url)
    if config.external_user_data:
        if not config.gigachat_key:
            raise SystemExit("Заполните GIGACHAT_AUTH_TOKEN в .env")
        if not consent_configured(db.settings()):
            raise SystemExit("Настройте и включите текст согласия в админке. Ссылка необязательна.")
        if not db.cards(eligible=True):
            raise SystemExit("Опубликуйте хотя бы одну публичную карточку для текущего режима.")
    import signal
    def terminate(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, terminate)
    with db.bot_lock(stop_on_disconnect=True):
        run_workers(config, db)


def run_workers(config, db):
    db.execute("UPDATE requests SET status='pending' WHERE status='processing'")
    db.execute("UPDATE requests SET status='ready' WHERE status='sending'")
    db.execute("UPDATE operator_outbox SET status='pending' WHERE status='sending'")
    db.execute("UPDATE feedback_surveys SET status='pending' WHERE status='sending'")
    db.purge()
    stop = threading.Event()

    def worker():
        engine = Engine(db,GigaChat(config),config)
        transport = VKTransport(config,db)
        while not stop.is_set():
            try:
                if engine.deliver(transport):
                    continue
                request = engine.claim()
                if request:
                    engine.process(request)
                else:
                    stop.wait(.3)
            except Exception:
                logging.error("Ошибка обработчика; содержимое переписки и ключи не выводятся.")
                stop.wait(2)

    ingress = Engine(db,None,config)

    def sync_incoming():
        sync = IncomingSync(db, ingress, vk_session(config).get_api())
        while not stop.is_set():
            try:
                sync.sync_recent(stop)
            except Exception:
                logging.warning('Ошибка сверки входящих сообщений VK; повтор через 30 секунд.')
            stop.wait(POLL_INTERVAL)

    threading.Thread(target=sync_incoming,name='vk-incoming-sync',daemon=True).start()

    def sync_marks():
        sync = ConversationMarkSync(db,vk_session(config).get_api(),config.group_id)
        while not stop.is_set():
            try:
                sync.sync_pending(stop)
            except Exception:
                logging.error('Ошибка синхронизации отметок VK; повтор в следующем цикле.')
            stop.wait(5)

    threading.Thread(target=sync_marks,name='vk-conversation-marks',daemon=True).start()

    def sync_staff():
        sync = StaffReplySync(db,Engine(db,None,config),vk_session(config).get_api())
        while not stop.is_set():
            try:
                sync.sync_open_tickets(stop)
            except Exception:
                logging.error('Ошибка сверки ответов сотрудников; повтор через 15 секунд.')
            stop.wait(15)

    staff_thread = threading.Thread(target=sync_staff,name='vk-staff-sync',daemon=True)
    staff_thread.start()

    def sync_profiles():
        profiles=ProfileSync(db,vk_session(config).get_api())
        while not stop.is_set():
            try:
                profiles.refresh()
            except Exception:
                logging.warning('Не удалось обновить имена VK; в админке остаются сохранённые данные и ID.')
            stop.wait(15)

    threading.Thread(target=sync_profiles,name='vk-profiles',daemon=True).start()

    def operator_worker():
        inbox=OperatorInbox(db)
        api=vk_session(config).get_api()
        while not stop.is_set():
            try:
                if inbox.deliver(api):
                    continue
            except Exception:
                logging.error('Ошибка отправки ответа сотрудника; содержимое не выводится.')
            stop.wait(.5)

    threading.Thread(target=operator_worker,name='operator-outbox',daemon=True).start()

    def feedback_worker():
        feedback=Feedback(db)
        transport=VKTransport(config,db)
        while not stop.is_set():
            try:
                feedback.sync_votes(transport.api,ingress,stop=stop)
                expire_sessions(db)
                if feedback.deliver(transport,ingress):
                    continue
            except Exception:
                logging.warning('Не удалось проверить опрос; повтор в следующем цикле.')
            stop.wait(15)

    threading.Thread(target=feedback_worker,name='feedback-surveys',daemon=True).start()
    with ThreadPoolExecutor(max_workers=4,thread_name_prefix="dialogue") as pool:
        for _ in range(4):
            pool.submit(worker)
        logging.info("Бот запущен. Обработчики: 4. Передача данных в ИИ: %s",config.external_user_data)
        try:
            while not stop.is_set():
                try:
                    session = vk_session(config)
                    staff_events = StaffReplySync(db,ingress,session.get_api())
                    poll = VkBotLongPoll(session,config.group_id,wait=20)
                    logging.info("VK Long Poll подключён. Ожидаю входящие сообщения сообщества.")
                    for event in poll.listen():
                        if event.type not in (VkBotEventType.MESSAGE_NEW, VkBotEventType.MESSAGE_REPLY):
                            continue
                        message = event.obj.get("message", event.obj)
                        if event.type == VkBotEventType.MESSAGE_REPLY:
                            staff_events.receive(message)
                            continue
                        receive_message(ingress, message)
                except (requests.RequestException,vk_api.exceptions.VkApiError):
                    logging.warning("Соединение с VK прервано. Повтор через 5 секунд.")
                    stop.wait(5)
        except KeyboardInterrupt:
            logging.info("Остановка бота…")
        finally:
            stop.set()


if __name__ == "__main__":
    main()

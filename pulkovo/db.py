import contextlib
import json
import re
import time

from .migrations import migrate
from .storage import pg_connect, BOT_LOCK, validate_database_url
from .resources import bind_answer
from .feedback import cancel_pending, record_activity, message_random_id
from .protection import admit, LIMIT_TEXT
from .dialogue_rules import GREETING_IDLE_SECONDS, SESSION_INTRO
from .consent import DEFAULT_CONSENT_TEXT
from .sessions import close_session, ensure_session, expire_idle, incoming_session


DEFAULT_SETTINGS = {
    "bot_enabled": "true",
    "session_intro": SESSION_INTRO,
    "search_strategy": "full", "search_limit": "8",
    "max_clarifications": "2", "consent_version": "draft-1", "consent_ready": "false",
    "consent_url": "", "consent_text": DEFAULT_CONSENT_TEXT,
    "handoff_text": "Обращение передано сотруднику. Автоматические ответы в этом диалоге приостановлены.",
    "retention_days": "30", "waiting_user_timeout_hours": "24", "feedback_enabled": "true",
}


def message_control(payload):
    try:
        value = json.loads(payload or '{}')
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


class Database:
    def __init__(self, dsn):
        self.dsn = validate_database_url(dsn)
        migrate(self.dsn)
        with self.connect() as con:
            con.executemany('INSERT INTO settings VALUES (?,?) ON CONFLICT DO NOTHING', DEFAULT_SETTINGS.items())

    def connect(self):
        return pg_connect(self.dsn)

    def all(self, sql, params=()):
        with self.connect() as con:
            return [dict(r) for r in con.execute(sql, params)]

    def one(self, sql, params=()):
        rows = self.all(sql, params)
        return rows[0] if rows else None

    def execute(self, sql, params=()):
        with self.connect() as con:
            return con.execute(sql, params).lastrowid

    def settings(self):
        return {r["key"]: r["value"] for r in self.all("SELECT * FROM settings")}

    def setting(self, key):
        return self.settings().get(key, "")

    def set_settings(self, values):
        with self.connect() as con:
            con.executemany("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", [(k, str(v)) for k, v in values.items()])
            if values.get('feedback_enabled') == 'false':
                con.execute("UPDATE feedback_surveys SET status='cancelled',reason='disabled',updated_at=? WHERE status IN ('pending','sending')", (time.time(),))

    def set_bot_enabled(self, enabled):
        value = 'true' if enabled else 'false'
        with self.connect() as con:
            con.lock_writes()
            changed = con.execute("UPDATE settings SET value=? WHERE key='bot_enabled' AND value<>?", (value, value))
            if not changed.rowcount:
                return
            if not enabled:
                queued = con.execute("""SELECT id,peer_id,payload,input_type FROM requests
                    WHERE status IN ('pending','processing','ready','sending') ORDER BY id""").fetchall()
                for request in queued:
                    self._route_manual(con, request)
                con.execute("UPDATE feedback_surveys SET status='cancelled',reason='bot_disabled',updated_at=? WHERE status IN ('pending','sending')", (time.time(),))
            con.execute("INSERT INTO audit(action,target,created_at) VALUES ('bot_enabled',?,?)", (value, time.time()))

    def _route_manual(self, con, request):
        control = message_control(request['payload'])
        action = control.get('action')
        if request['input_type'] != 'service' and action not in ('feedback', 'feedback_open', 'agree', 'revoke'):
            reason = 'bot_disabled'
            if action == 'decline':
                reason = 'consent_declined'
            elif action == 'operator':
                reason = 'user_requested_operator'
            urgent = control.get('local_intent') in ('emergency_child', 'emergency_safety')
            if urgent:
                reason = control['local_intent']
            existing = con.execute("SELECT id FROM tickets WHERE peer_id=? AND status IN ('open','waiting_user')", (request['peer_id'],)).fetchone()
            if urgent or not existing:
                self._handoff(con, request, reason)
        con.execute("""UPDATE requests SET status='done',outcome='human_mode',reason='bot_disabled',
            reply=NULL,keyboard=NULL,feedback_keyboard='',updated_at=? WHERE id=?""", (time.time(), request['id']))

    def _refresh_ticket_topics(self, con, peer_id):
        for ticket in con.execute("SELECT * FROM tickets WHERE peer_id=? AND status IN ('open','waiting_user') AND topic_source='auto'",(peer_id,)).fetchall():
            previous_closed=con.execute('SELECT coalesce(max(closed_at),0) FROM tickets WHERE peer_id=? AND id<?',(peer_id,ticket['id'])).fetchone()[0]
            found=con.execute("SELECT id,topic FROM requests WHERE peer_id=? AND created_at>? AND nullif(trim(topic),'') IS NOT NULL ORDER BY id DESC LIMIT 1",(peer_id,previous_closed)).fetchone()
            if found and (ticket['topic']!=found['topic'] or ticket['topic_request_id']!=found['id']):
                con.execute('UPDATE tickets SET topic=?,topic_request_id=?,topic_version=topic_version+1 WHERE id=?',(found['topic'],found['id'],ticket['id']))

    def refresh_ticket_topics(self, peer_id):
        with self.connect() as con:
            con.lock_writes()
            self._refresh_ticket_topics(con,peer_id)

    def set_ticket_topic(self, peer_id, ticket_id, topic, expected_version):
        topic=topic.strip()
        if not topic or len(topic)>250:
            raise ValueError('Укажите тему обращения длиной до 250 символов.')
        with self.connect() as con:
            con.lock_writes()
            result=con.execute("UPDATE tickets SET topic=?,topic_source='manual',topic_request_id=NULL,topic_version=topic_version+1 WHERE id=? AND peer_id=? AND topic_version=?",(topic,ticket_id,peer_id,expected_version))
            if not result.rowcount:
                raise ValueError('Тема уже изменена или обращение недоступно. Обновите страницу.')
            con.execute("INSERT INTO audit(action,target,created_at) VALUES ('ticket_topic_changed',?,?)",(str(ticket_id),time.time()))

    def ticket_details(self, peer_id, ticket_id):
        return self.one("""SELECT t.*,
            coalesce((SELECT max(previous.closed_at) FROM tickets previous
                      WHERE previous.peer_id=t.peer_id AND previous.id<t.id),0) period_start
            FROM tickets t WHERE t.peer_id=? AND t.id=?""",(peer_id,ticket_id))

    def ticket_rows(self, state, limit=None):
        rows=self.all("""SELECT t.*,r.tone,r.user_id,r.input_type,
            trim(coalesce(p.first_name,'')||' '||coalesce(p.last_name,'')) user_name,
            (SELECT x.text FROM requests x WHERE x.peer_id=t.peer_id
             AND x.created_at>coalesce((SELECT max(previous.closed_at) FROM tickets previous WHERE previous.peer_id=t.peer_id AND previous.id<t.id),0)
             AND x.created_at<=coalesce(t.closed_at,1e30) ORDER BY x.id DESC LIMIT 1) last_text
            FROM tickets t JOIN requests r ON r.id=t.request_id
            LEFT JOIN vk_profiles p ON p.user_id=r.user_id WHERE t.status=? ORDER BY CASE WHEN t.reason IN ('emergency_child','emergency_safety') THEN 0 ELSE 1 END,t.created_at""",(state,))
        return rows if limit is None else rows[:limit]

    def cards(self, eligible=False):
        sql = "SELECT * FROM cards"
        params = ()
        if eligible:
            sql += " WHERE status='published' AND visibility='public'"
        return self.all(sql + " ORDER BY topic,id", params)

    def dialogue_rows(self, state='all', limit=None):
        rows=self.all("""SELECT * FROM (
            SELECT c.peer_id,c.user_id,c.bot_paused_until,t.id,t.request_id,t.topic_source,t.topic_request_id,
            CASE WHEN c.human_mode=0 THEN 'bot' WHEN t.status='waiting_user' THEN 'waiting_user' ELSE 'open' END status,
            CASE WHEN c.human_mode=1 THEN coalesce(t.topic,'') WHEN q.id>t.request_id THEN q.topic ELSE coalesce(nullif(t.topic,''),q.topic,'') END topic,
            CASE WHEN c.human_mode=1 THEN coalesce(t.reason,'') ELSE '' END reason,
            CASE WHEN c.human_mode=1 THEN coalesce(t.auto_close_paused,0) ELSE 0 END auto_close_paused,
            t.last_staff_reply_at,r.created_at,r.text last_text,
            greatest(r.updated_at,coalesce((SELECT max(created_at) FROM staff_replies s WHERE s.peer_id=c.peer_id),0)) last_activity,
            trim(coalesce(p.first_name,'')||' '||coalesce(p.last_name,'')) user_name
            FROM conversations c JOIN requests r ON r.id=(SELECT max(id) FROM requests WHERE peer_id=c.peer_id)
            LEFT JOIN tickets t ON t.id=(SELECT max(id) FROM tickets WHERE peer_id=c.peer_id)
            LEFT JOIN requests q ON q.id=(SELECT max(id) FROM requests WHERE peer_id=c.peer_id AND nullif(trim(topic),'') IS NOT NULL)
            LEFT JOIN vk_profiles p ON p.user_id=c.user_id
            ) WHERE ?='all' OR status=? ORDER BY CASE WHEN status='open' AND reason IN ('emergency_child','emergency_safety') THEN 0 ELSE 1 END,last_activity DESC""",(state,state))
        return rows if limit is None else rows[:limit]

    def render_answer(self, card, resources=None):
        if resources is None:
            resources = {r["key"]: r["value"] for r in self.all("SELECT * FROM resources WHERE visibility='public'")}
        def replace(m):
            if not resources.get(m[1]):
                raise ValueError(f"Не заполнен справочник: {m[1]}")
            return resources[m[1]]
        return re.sub(r"\{([a-z][a-z0-9_]*)\}", replace, card["answer"])

    def save_card(self, data, card_id=None, expected_version=None, *, editor_resources=None):
        fields = ["topic", "title", "question_variants", "answer", "conditions", "action", "visibility", "status", "issues", "reviewed", "source", "source_key"]
        defaults = {"question_variants": "[]", "answer": "", "conditions": "", "action": "answer", "visibility": "public", "status": "draft", "issues": "[]", "reviewed": 0, "source": "", "source_key": None}
        values = defaults | data
        for field in ("question_variants", "issues"):
            if isinstance(values[field], list):
                values[field] = json.dumps(values[field], ensure_ascii=False)
        if not values.get("title", "").strip() or not values.get("topic", "").strip():
            raise ValueError("Заполните тему и название.")
        with self.connect() as con:
            con.lock_writes()
            if editor_resources is not None and values['visibility']=='public':
                values['answer'] = bind_answer(con,values['answer'],editor_resources)
            if values["status"] == "published":
                if not values["reviewed"] or not values["answer"].strip():
                    raise ValueError("Для публикации нужен готовый ответ.")
                resources = {r['key']:r['value'] for r in con.execute("SELECT key,value FROM resources WHERE visibility='public'")}
                rendered = self.render_answer(values, resources)
                if re.search(r"\[имя\]|\[Вариант из строки|\(ссылка\)|\b[ХхXx]{2}\b|https?:\s+//", rendered, re.I):
                    raise ValueError("В ответе остались незаполненные подстановки или некорректная ссылка.")
                if len(rendered) > 3500:
                    raise ValueError("Ответ должен быть не длиннее 3500 символов.")
            now = time.time()
            if card_id:
                old = con.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
                if not old or expected_version != old["version"]:
                    raise ValueError("Карточка уже изменена. Обновите страницу перед сохранением.")
                values["source_key"] = old["source_key"]
                version = old["version"] + 1
                con.execute("UPDATE cards SET " + ",".join(f"{f}=?" for f in fields) + ",version=?,updated_at=? WHERE id=?", [values[f] for f in fields] + [version, now, card_id])
            else:
                version = 1
                cur = con.execute("INSERT INTO cards(" + ",".join(fields) + ",version,updated_at) VALUES (" + ",".join("?" for _ in fields) + ",?,?)", [values[f] for f in fields] + [version, now])
                card_id = cur.lastrowid
            row = dict(con.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone())
            con.execute("INSERT INTO card_versions(card_id,version,snapshot,created_at) VALUES (?,?,?,?)", (card_id, version, json.dumps(row, ensure_ascii=False), now))
            con.execute("INSERT INTO audit(action,target,created_at) VALUES ('save_card',?,?)", (str(card_id), now))
            return card_id

    def conversation(self, peer_id, user_id=None):
        self.execute('INSERT INTO conversations(peer_id,user_id,updated_at) VALUES (?,?,?) ON CONFLICT DO NOTHING', (peer_id, user_id or peer_id, time.time()))
        return self.one("SELECT * FROM conversations WHERE peer_id=?", (peer_id,))

    def consent_offer(self, peer_id):
        """Only a successfully delivered offer for the current dialogue state."""
        return self.one("""SELECT r.* FROM requests r JOIN conversations c ON c.peer_id=r.peer_id
            WHERE r.peer_id=? AND r.status='sent' AND r.outcome='consent_required'
            AND r.consent_prompt_version=(SELECT value FROM settings WHERE key='consent_version')
            AND r.consent_prompt_generation=c.generation AND r.updated_at>=?
            AND c.human_mode=0 AND c.bot_paused_until<=?
            AND NOT (c.consent_state='accepted' AND c.consent_version=r.consent_prompt_version)
            ORDER BY r.id DESC LIMIT 1""", (peer_id,time.time()-86400,time.time()))

    def record_consent(self, peer_id, user_id, action, event_key, *, text_snapshot=None, expected_version=None):
        with self.connect() as con:
            con.lock_writes()
            settings=dict(con.execute('SELECT key,value FROM settings'))
            if expected_version is not None and expected_version!=settings['consent_version']:
                return False
            inserted = con.execute('INSERT INTO consent_events(peer_id,user_id,action,version,document_url,text_snapshot,vk_event_key,created_at) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING', (peer_id, user_id, action, settings["consent_version"], settings["consent_url"], text_snapshot if text_snapshot is not None else settings["consent_text"], event_key, time.time())).rowcount
            if not inserted:
                return False
            con.execute("UPDATE conversations SET consent_state=?,consent_version=?,generation=generation+1,clarification_count=0,updated_at=? WHERE peer_id=?", (action, settings["consent_version"], time.time(), peer_id))
            cancel_pending(con,peer_id,'consent_changed')
            if action != "accepted":
                con.execute("UPDATE requests SET text='',attachments='[]',image_descriptions='[]' WHERE peer_id=?", (peer_id,))
                con.execute("UPDATE requests SET status='cancelled',reply=NULL,keyboard=NULL WHERE peer_id=? AND status='ready' AND ai_generation IS NOT NULL", (peer_id,))
            return True

    def allowed(self, peer_id, generation=None):
        c = self.conversation(peer_id)
        settings = self.settings()
        return settings['bot_enabled'] == 'true' and c["consent_state"] == "accepted" and c["consent_version"] == settings["consent_version"] and not c["human_mode"] and c['bot_paused_until'] <= time.time() and (generation is None or c["generation"] == generation)

    def enqueue(self, peer_id, user_id, event_key, text="", attachments=None, payload="", *, vk_cmid=0, vk_date=0, is_feedback=False, protect=False):
        c = self.conversation(peer_id, user_id)
        control = message_control(payload)
        # Переписка с сотрудником хранится для админки независимо от согласия на ИИ.
        # Передача в ИИ отдельно ограничена allowed() и human_mode.
        permitted = bool(c['human_mode']) or (c["consent_state"] == "accepted" and c["consent_version"] == self.setting("consent_version"))
        attachments = attachments or []
        with self.connect() as con:
            con.lock_writes()
            if con.execute('SELECT 1 FROM requests WHERE event_key=?',(event_key,)).fetchone():
                return None
            manual = con.execute("SELECT value FROM settings WHERE key='bot_enabled'").fetchone()[0] == 'false'
            if manual and control.get('action') in (None, 'operator'):
                permitted = True  # Новый вопрос сразу поступает сотруднику.
            limited,notice = admit(con,peer_id,control,c['human_mode'] or manual,time.time()) if protect else ('',False)
            if limited:
                cancel_pending(con,peer_id,'rate_limited')
            if limited and not notice:
                return None
            if not limited:
                expire_idle(con,time.time(),peer_id)
            cur = con.execute('INSERT INTO requests(event_key,peer_id,user_id,text,attachments,input_type,payload,random_id,created_at,updated_at,vk_cmid,vk_date) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING', (event_key, peer_id, user_id, text if permitted else "", json.dumps(attachments) if permitted else "[]", "mixed" if text and attachments else "image" if attachments else "text", payload, message_random_id(con), time.time(), time.time(), vk_cmid, vk_date))
            if limited:
                con.execute("UPDATE requests SET status='ready',outcome='rate_limited',reason=?,reply=?,keyboard=? WHERE id=?",(limited,LIMIT_TEXT,json.dumps({'one_time':True,'buttons':[]}),cur.lastrowid))
            if cur.rowcount and not is_feedback:
                if not limited:
                    closing_remark = not attachments and control.get('local_intent') in ('thanks','farewell')
                    session_id=incoming_session(con,peer_id,time.time(),closing_remark=closing_remark)
                    con.execute('UPDATE requests SET session_id=? WHERE id=?',(session_id,cur.lastrowid))
                con.execute("UPDATE tickets SET status='open',staff_wait_started_at=? WHERE peer_id=? AND status='waiting_user'", (time.time(),peer_id))
                record_activity(con,peer_id,cur.lastrowid,time.time())
            elif cur.rowcount and is_feedback:
                token=control.get('token','')
                con.execute('UPDATE requests SET session_id=(SELECT r.session_id FROM feedback_surveys f JOIN requests r ON r.id=f.request_id WHERE f.peer_id=? AND f.token=?) WHERE id=?',(peer_id,token,cur.lastrowid))
            if manual and cur.rowcount:
                self._route_manual(con, dict(id=cur.lastrowid,peer_id=peer_id,payload=payload,input_type='incoming'))
            return cur.lastrowid

    def staff_replied(self, peer_id, event_key, admin_id, vk_cmid, sent_at, *, expected_ticket_id=None, text=None, attachments=None, source='vk', staff_name='', basis_request_id=None, history_only=False):
        with self.connect() as con:
            con.lock_writes()
            active = con.execute("SELECT * FROM tickets WHERE peer_id=? AND status IN ('open','waiting_user')", (peer_id,)).fetchone()
            # Сверка истории не должна заново открывать обращение, завершённое
            # сотрудником, пока выполнялся запрос к VK.
            if expected_ticket_id is not None and (not active or active['id'] != expected_ticket_id):
                return False
            latest = con.execute("SELECT * FROM requests WHERE peer_id=? AND coalesce(json_action(payload),'') NOT IN ('feedback','feedback_open') AND input_type!='service' ORDER BY id DESC LIMIT 1", (peer_id,)).fetchone()
            existing = con.execute('SELECT id,text,attachments,vk_cmid FROM staff_replies WHERE event_key=? OR (peer_id=? AND vk_cmid>0 AND vk_cmid=?)',(event_key,peer_id,vk_cmid)).fetchone()
            if existing:
                body = text if text is not None else existing['text']
                files = json.dumps(attachments,ensure_ascii=False) if attachments is not None else existing['attachments']
                if body!=existing['text'] or files!=existing['attachments'] or vk_cmid>existing['vk_cmid']:
                    con.execute('UPDATE staff_replies SET text=?,attachments=?,vk_cmid=greatest(vk_cmid,?),updated_at=? WHERE id=?',(body,files,vk_cmid,time.time(),existing['id']))
                return False
            if not latest:
                return False
            previous = con.execute('SELECT max(vk_cmid) cmid,max(created_at) sent_at FROM staff_replies WHERE peer_id=?', (peer_id,)).fetchone()
            con.execute('INSERT INTO staff_replies(event_key,peer_id,vk_cmid,admin_id,created_at,text,attachments,source,staff_name,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)', (event_key,peer_id,vk_cmid,admin_id,sent_at,text or '',json.dumps(attachments or [],ensure_ascii=False),source,staff_name,time.time()))
            if history_only:
                return True
            if (vk_cmid and previous['cmid'] and vk_cmid <= previous['cmid']) or (not vk_cmid and previous['sent_at'] and sent_at < previous['sent_at']):
                return True
            last_closed = con.execute("SELECT max(closed_at) FROM tickets WHERE peer_id=? AND status='closed'", (peer_id,)).fetchone()[0]
            if last_closed and sent_at <= last_closed:
                return True
            newer_incoming = (vk_cmid < latest['vk_cmid']) if vk_cmid and latest['vk_cmid'] else sent_at < (latest['vk_date'] or int(latest['created_at']))
            if basis_request_id is not None and latest['id'] > basis_request_id:
                newer_incoming = True
            status = 'open' if newer_incoming else 'waiting_user'
            ensure_session(con,peer_id,time.time())
            if active:
                first_wait=con.execute("""SELECT min(created_at) at FROM requests WHERE peer_id=? AND input_type!='service'
                    AND created_at>=? AND CASE WHEN vk_cmid>0 AND ?>0 THEN vk_cmid>? ELSE coalesce(nullif(vk_date,0),created_at)>? END
                    AND coalesce(json_action(payload),'') NOT IN ('feedback','feedback_open')""",
                    (peer_id,active['created_at'],vk_cmid,vk_cmid,sent_at)).fetchone()['at']
                con.execute("""UPDATE tickets SET status=?,staff_wait_started_at=CASE WHEN ?='open'
                    AND (status='waiting_user' OR coalesce(last_staff_reply_at,0)<?) THEN ? ELSE staff_wait_started_at END,
                    last_staff_reply_at=greatest(coalesce(last_staff_reply_at,0),?) WHERE id=?""",
                    (status,status,sent_at,first_wait or latest['created_at'],sent_at,active['id']))
            else:
                con.execute('INSERT INTO tickets(peer_id,request_id,reason,status,created_at,last_staff_reply_at) VALUES (?,?,?,?,?,?)', (peer_id,latest['id'],'staff_joined',status,time.time(),sent_at))
            self._refresh_ticket_topics(con,peer_id)
            con.execute('UPDATE conversations SET human_mode=1,generation=generation+1,updated_at=? WHERE peer_id=?', (time.time(),peer_id))
            cancel_pending(con,peer_id,'staff_joined')
            con.execute("UPDATE requests SET status='cancelled',reason='staff_joined',reply=NULL WHERE peer_id=? AND status='ready' AND outcome IN ('answer','clarify','handoff','thanks','greeting','farewell','flight_info')", (peer_id,))
            return True

    def handoff(self, request, reason):
        with self.connect() as con:
            con.lock_writes()
            if con.execute("SELECT 1 FROM requests WHERE id=? AND reason='bot_disabled'", (request['id'],)).fetchone():
                return
            self._handoff(con, request, reason)

    def _handoff(self, con, request, reason):
        ensure_session(con,request['peer_id'],time.time())
        con.execute("UPDATE conversations SET human_mode=1,generation=generation+1,updated_at=? WHERE peer_id=?", (time.time(), request["peer_id"]))
        cancel_pending(con,request['peer_id'],'handoff')
        con.execute('INSERT INTO tickets(peer_id,request_id,reason,created_at) VALUES (?,?,?,?) ON CONFLICT DO NOTHING', (request["peer_id"], request["id"], reason, time.time()))
        if reason.startswith('emergency_'):
            con.execute("UPDATE tickets SET reason=?,status='open',auto_close_paused=1 WHERE peer_id=? AND status IN ('open','waiting_user')",(reason,request['peer_id']))
        self._refresh_ticket_topics(con,request['peer_id'])

    def _check_dialogue_revision(self, con, peer_id, expected_revision):
        if expected_revision is not None:
            from .operator import OperatorInbox
            if OperatorInbox(self).revision(peer_id,con)!=expected_revision:
                raise ValueError('Диалог изменился. Проверьте новые сообщения и повторите действие.')

    def take_dialogue(self, peer_id, expected_revision):
        with self.connect() as con:
            con.lock_writes()
            self._check_dialogue_revision(con,peer_id,expected_revision)
            latest=con.execute('SELECT id FROM requests WHERE peer_id=? ORDER BY id DESC LIMIT 1',(peer_id,)).fetchone()
            if not latest:
                raise ValueError('В диалоге пока нет сообщений.')
            now=time.time()
            ensure_session(con,peer_id,now)
            con.execute("INSERT INTO tickets(peer_id,request_id,reason,status,created_at) VALUES (?,?,'staff_joined','open',?) ON CONFLICT DO NOTHING",(peer_id,latest['id'],now))
            con.execute('UPDATE conversations SET human_mode=1,generation=generation+1,updated_at=? WHERE peer_id=?',(now,peer_id))
            con.execute("UPDATE requests SET status='cancelled',reply=NULL,reason='staff_joined' WHERE peer_id=? AND status='ready' AND outcome IN ('answer','clarify','handoff','thanks','greeting','farewell','flight_info')",(peer_id,))
            cancel_pending(con,peer_id,'staff_joined')
            self._refresh_ticket_topics(con,peer_id)
            con.execute("INSERT INTO audit(action,target,created_at) VALUES ('take_dialogue',?,?)",(str(peer_id),now))

    def pause_bot(self, peer_id, paused, expected_revision):
        with self.connect() as con:
            con.lock_writes()
            self._check_dialogue_revision(con,peer_id,expected_revision)
            now=time.time()
            con.execute('UPDATE conversations SET bot_paused_until=?,generation=generation+1,updated_at=? WHERE peer_id=?',(now+86400 if paused else 0,now,peer_id))
            if paused:
                con.execute("UPDATE requests SET status='cancelled',reply=NULL,reason='bot_paused' WHERE peer_id=? AND status='ready' AND outcome NOT IN ('consent_revoked','consent_accepted','feedback')",(peer_id,))
            cancel_pending(con,peer_id,'bot_paused')
            con.execute('INSERT INTO audit(action,target,created_at) VALUES (?,?,?)',('pause_bot' if paused else 'unpause_bot',str(peer_id),now))

    def resume(self, peer_id, expected_revision=None):
        with self.connect() as con:
            con.lock_writes()
            self._check_dialogue_revision(con,peer_id,expected_revision)
            c=con.execute('SELECT bot_paused_until FROM conversations WHERE peer_id=?',(peer_id,)).fetchone()
            if c and c['bot_paused_until']>time.time():
                raise ValueError('Сначала снимите ограничение автоответов в разделе «Спам и ограничения».')
            if con.execute("SELECT 1 FROM operator_outbox WHERE peer_id=? AND status IN ('pending','sending','failed')",(peer_id,)).fetchone():
                raise ValueError('Сначала дождитесь отправки ответа или отмените неотправленный ответ.')
            self._refresh_ticket_topics(con,peer_id)
            con.execute("UPDATE conversations SET human_mode=0,generation=generation+1,clarification_count=0,updated_at=? WHERE peer_id=?", (time.time(), peer_id))
            con.execute("""UPDATE requests SET status='done',outcome='human_mode',reason='closed_by_staff',reply=NULL,updated_at=?
                WHERE peer_id=? AND status IN ('pending','processing')
                AND coalesce(json_action(payload),'') NOT IN ('agree','revoke','feedback','feedback_open')""",(time.time(),peer_id))
            con.execute("UPDATE requests SET status='cancelled',reply=NULL,reason='closed_by_staff' WHERE peer_id=? AND status='ready' AND outcome IN ('answer','clarify','handoff','thanks','greeting','farewell','flight_info','rate_limited','input_rejected')",(peer_id,))
            cancel_pending(con,peer_id,'returned_to_bot')
            con.execute("UPDATE tickets SET status='closed',closed_at=?,closure_reason='manual' WHERE peer_id=? AND status IN ('open','waiting_user')", (time.time(), peer_id))
            close_session(con,peer_id,'manual',time.time())
            con.execute("INSERT INTO audit(action,target,created_at) VALUES ('resume_bot',?,?)", (str(peer_id), time.time()))

    def pause_auto_close(self, peer_id, ticket_id, paused):
        with self.connect() as con:
            con.lock_writes()
            changed=con.execute("UPDATE tickets SET auto_close_paused=? WHERE id=? AND peer_id=? AND status IN ('open','waiting_user')",(int(paused),ticket_id,peer_id)).rowcount
            if not changed:
                raise ValueError('Обращение уже завершено. Обновите страницу.')
            con.execute("INSERT INTO audit(action,target,created_at) VALUES (?,?,?)",('ticket_auto_close_paused' if paused else 'ticket_auto_close_enabled',str(ticket_id),time.time()))

    def reopen_waiting_ticket(self, ticket_id, last_staff_reply_at, *, started_at=None):
        now=time.time()
        started_at=now if started_at is None else min(now,started_at)
        with self.connect() as con:
            return con.execute("""UPDATE tickets SET status='open',
                staff_wait_started_at=CASE WHEN status='waiting_user' OR coalesce(last_staff_reply_at,0)<?
                    THEN greatest(created_at,?) ELSE staff_wait_started_at END,
                last_staff_reply_at=greatest(coalesce(last_staff_reply_at,0),?)
                WHERE id=? AND status IN ('open','waiting_user') AND coalesce(last_staff_reply_at,0)<=?
                AND (status='waiting_user' OR coalesce(last_staff_reply_at,0)<?)""",
                (last_staff_reply_at,started_at,last_staff_reply_at,ticket_id,last_staff_reply_at,last_staff_reply_at)).rowcount

    def expire_unanswered_ticket(self,ticket_id,*,now=None):
        """Return control only after a successful VK history check by StaffReplySync."""
        now=time.time() if now is None else now
        with self.connect() as con:
            con.lock_writes()
            if con.execute("SELECT value FROM settings WHERE key='bot_enabled'").fetchone()[0] == 'false':
                return False
            ticket=con.execute("""SELECT t.* FROM tickets t JOIN conversations c ON c.peer_id=t.peer_id
                WHERE t.id=? AND t.status='open' AND t.auto_close_paused=0
                AND coalesce(t.staff_wait_started_at,t.created_at)<=? AND c.human_mode=1 AND c.bot_paused_until<=?
                AND NOT EXISTS (SELECT 1 FROM requests r WHERE r.peer_id=t.peer_id AND r.status IN ('pending','processing','ready','sending'))
                AND NOT EXISTS (SELECT 1 FROM operator_outbox o WHERE o.peer_id=t.peer_id AND o.status IN ('pending','sending','failed'))""",
                (ticket_id,now-86400,now)).fetchone()
            if not ticket:
                return False
            peer=ticket['peer_id']
            self._refresh_ticket_topics(con,peer)
            con.execute("UPDATE tickets SET status='closed',closure_reason='staff_timeout',closed_at=? WHERE id=?",(now,ticket_id))
            close_session(con,peer,'staff_timeout',now)
            con.execute('UPDATE conversations SET human_mode=0,generation=generation+1,clarification_count=0,updated_at=? WHERE peer_id=?',(now,peer))
            state=con.execute('SELECT * FROM conversations WHERE peer_id=?',(peer,)).fetchone()
            session=con.execute('SELECT session_id FROM requests WHERE id=?',(ticket['request_id'],)).fetchone()
            text='К сожалению, сотрудник не ответил в течение 24 часов. Автоматический помощник снова на связи. Если вопрос еще актуален, напишите его, и я постараюсь помочь.'
            con.execute("""INSERT INTO requests(event_key,peer_id,user_id,input_type,payload,status,outcome,reason,reply,keyboard,
                random_id,ai_generation,session_id,created_at,updated_at,topic)
                VALUES (?,?,?,'service','{}','ready','staff_timeout','staff_timeout',?,?,?,?,?,?,?,?)""",
                (f'staff-timeout:{ticket_id}',peer,state['user_id'],text,json.dumps({'one_time':True,'buttons':[]}),
                 message_random_id(con),state['generation'],session['session_id'],now,now,con.execute('SELECT topic FROM tickets WHERE id=?',(ticket_id,)).fetchone()['topic']))
            con.execute("INSERT INTO audit(action,target,created_at) VALUES ('staff_wait_expired',?,?)",(str(ticket_id),now))
            return True

    def expire_waiting_ticket(self, ticket_id, *, now=None):
        """Вызывать после успешной сверки с VK, без отправки сообщений пассажиру."""
        now=time.time() if now is None else now
        with self.connect() as con:
            con.lock_writes()
            if con.execute("SELECT value FROM settings WHERE key='bot_enabled'").fetchone()[0] == 'false':
                return False
            hours=int(con.execute("SELECT value FROM settings WHERE key='waiting_user_timeout_hours'").fetchone()[0])
            if hours<=0:
                return False
            ticket=con.execute("""SELECT * FROM tickets t WHERE id=? AND status='waiting_user'
                AND auto_close_paused=0 AND last_staff_reply_at IS NOT NULL AND last_staff_reply_at<=?
                AND NOT EXISTS (SELECT 1 FROM conversations c WHERE c.peer_id=t.peer_id AND c.bot_paused_until>?)
                AND NOT EXISTS (SELECT 1 FROM requests r WHERE r.peer_id=t.peer_id AND r.status IN ('pending','processing','ready','sending'))
                AND NOT EXISTS (SELECT 1 FROM operator_outbox o WHERE o.peer_id=t.peer_id AND o.status IN ('pending','sending','failed'))""",(ticket_id,now-hours*3600,now)).fetchone()
            if not ticket:
                return False
            self._refresh_ticket_topics(con,ticket['peer_id'])
            con.execute("UPDATE tickets SET status='closed',closure_reason='inactivity',closed_at=? WHERE id=?",(now,ticket_id))
            close_session(con,ticket['peer_id'],'inactivity',now)
            con.execute("UPDATE conversations SET human_mode=0,generation=generation+1,clarification_count=0,updated_at=? WHERE peer_id=?",(now,ticket['peer_id']))
            con.execute("INSERT INTO audit(action,target,created_at) VALUES ('ticket_closed_inactive',?,?)",(str(ticket_id),now))
            return True

    def save_image_descriptions(self, request, generation, descriptions):
        with self.connect() as con:
            result=con.execute("""UPDATE requests SET image_descriptions=? WHERE id=? AND peer_id=?
                AND EXISTS (SELECT 1 FROM conversations c WHERE c.peer_id=requests.peer_id
                AND c.human_mode=0 AND c.consent_state='accepted' AND c.generation=?
                AND c.consent_version=(SELECT value FROM settings WHERE key='consent_version'))""",
                (json.dumps(descriptions,ensure_ascii=False),request['id'],request['peer_id'],generation))
            return bool(result.rowcount)

    def has_recent_reply(self, peer_id, request_id):
        # Social continuity survives thanks, restart, and a handover to/from staff.
        cutoff = time.time() - GREETING_IDLE_SECONDS
        return bool(self.one("""SELECT 1 FROM requests
            WHERE peer_id=? AND id<? AND status='sent' AND reply IS NOT NULL
                AND updated_at>=?
            UNION ALL SELECT 1 FROM staff_replies WHERE peer_id=? AND created_at>=?
            LIMIT 1""", (peer_id, request_id, cutoff, peer_id, cutoff)))

    def has_session_reply(self, request):
        return bool(self.one("""SELECT 1 FROM requests WHERE peer_id=? AND session_id=?
            AND id<? AND status='sent' AND reply IS NOT NULL LIMIT 1""",
            (request['peer_id'],request.get('session_id'),request['id'])))

    def needs_session_intro(self, request):
        if request.get('session_id') is None or self.has_session_reply(request):
            return False
        # VK greets new users. Earlier sessions or an earlier consent identify
        # returning users, including conversations created before session tracking.
        return bool(self.one("""SELECT 1 FROM dialogue_sessions WHERE peer_id=? AND id<?
            UNION ALL SELECT 1 FROM consent_events WHERE peer_id=? AND action='accepted'
                AND vk_event_key<>? LIMIT 1""",
            (request['peer_id'],request['session_id'],request['peer_id'],request['event_key'])))

    def pending_photo(self, request, generation):
        # A delivered local question keeps its photo until the next substantive
        # reply, within the same open session and consent/operator generation.
        row = self.one("""SELECT attachments,reason FROM requests WHERE peer_id=?
            AND session_id=? AND id<? AND status='sent' AND ai_generation=?
            AND outcome IN ('answer','clarify','thanks','farewell','flight_info')
            AND EXISTS (SELECT 1 FROM dialogue_sessions s WHERE s.id=requests.session_id AND s.closed_at IS NULL)
            ORDER BY id DESC LIMIT 1""",
            (request['peer_id'],request.get('session_id'),request['id'],generation))
        return json.loads(row['attachments']) if row and row['reason']=='awaiting_photo_question' else []

    def history(self, peer_id, limit=4):
        generation = self.conversation(peer_id)["generation"]
        rows=list(reversed(self.all("SELECT text,reply,intro_text,image_descriptions FROM requests WHERE peer_id=? AND status='sent' AND ai_generation=? AND session_id=(SELECT id FROM dialogue_sessions WHERE peer_id=requests.peer_id AND closed_at IS NULL) AND outcome IN ('answer','clarify') AND flight_query IS NULL AND updated_at>=? AND id>coalesce((SELECT max(id) FROM requests WHERE peer_id=? AND outcome IN ('thanks','farewell') AND status='sent'),0) ORDER BY id DESC LIMIT ?", (peer_id, generation,time.time()-1800, peer_id, limit))))
        for row in rows:
            intro=row.pop('intro_text')
            if intro and row['reply'] and row['reply'].startswith(intro+'\n\n'):
                row['reply']=row['reply'][len(intro)+2:]
            images=json.loads(row.pop('image_descriptions'))
            if images:
                row['image_descriptions']=images
        # A photo awaiting its question has neither text nor a description yet.
        return [row for row in rows if row['text'].strip() or row.get('image_descriptions')]

    def purge(self):
        cutoff = time.time() - max(1, int(self.setting("retention_days"))) * 86400
        self.execute("UPDATE requests SET text='',attachments='[]',reply=NULL,image_descriptions='[]',flight_query=NULL,flight_valid_until=NULL WHERE created_at<? AND status NOT IN ('pending','processing','ready','sending')", (cutoff,))
        self.execute("UPDATE staff_replies SET text='',attachments='[]' WHERE created_at<?",(cutoff,))
        self.execute("UPDATE operator_outbox SET text='' WHERE created_at<? AND status IN ('sent','cancelled')",(cutoff,))
        self.execute('DELETE FROM protection_buckets WHERE updated_at<?',(cutoff,))
        self.execute('DELETE FROM protection_events WHERE last_at<?',(cutoff,))
        self.execute('DELETE FROM vk_incoming_checkpoints WHERE checked_at<?',(cutoff,))

    @contextlib.contextmanager
    def bot_lock(self, *, stop_on_disconnect=False):
        """One Long Poll consumer per PostgreSQL database, including across hosts."""
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True, connect_timeout=10) as con:
            if not con.execute('SELECT pg_try_advisory_lock(%s)', (BOT_LOCK,)).fetchone()[0]:
                raise RuntimeError('Бот уже запущен для этой базы PostgreSQL.')
            import threading
            stopped = threading.Event()
            def monitor():
                import logging
                import os
                import signal
                while not stopped.wait(5):
                    try:
                        con.execute('SELECT 1')
                    except psycopg.Error:
                        logging.error('Потеряно соединение блокировки бота с PostgreSQL. Остановка для безопасного перезапуска.')
                        os.kill(os.getpid(), signal.SIGTERM)
                        return
            thread = threading.Thread(target=monitor, name='postgres-bot-lock', daemon=True) if stop_on_disconnect else None
            if thread:
                thread.start()
            try:
                yield
            finally:
                stopped.set()
                if thread:
                    thread.join(timeout=10)

import json
import time

from .ai import AIError, AccessStopped, download_image
from .consent import consent_configured, consent_message, is_typed_consent, is_typed_decline
from .search import searcher
from .dialogue_rules import SESSION_INTRO, GREETING_PROMPT, THANKS_TEXT, FAREWELL_TEXT, FEEDBACK_THANKS_TEXT, is_greeting, is_thanks, is_farewell, without_opening_greeting
from .feedback import Feedback, message_random_id, display_reply, rating_button
from .flights import SHARED_BOARD, answer_query, previous_query
from .flight_intent import flight_input
from .routing import STAFF_REASONS, handoff_reason, needs_full_catalog, selections, selected_cards, combined_reply
from .protection import Protection, instruction_attack, UNSAFE_TEXT, TOO_LONG_TEXT, AI_LIMIT_TEXT
from .keyboards import reply_keyboard
from .moderation import COURTESY_TEXT, analyze, protect_decision
from .diagnostics import record_processing_error
from .passenger_intents import wants_staff, emergency, emergency_reply
from .feedback_keyboard import track_prompt
from .dialogue_rules import is_emoji_only


def keyboard(buttons):
    return json.dumps({"one_time":True,"buttons":[[{"action":{"type":"text","label":label,"payload":json.dumps(payload,ensure_ascii=False)},"color":"primary" if i == 0 else "secondary"}] for i,(label,payload) in enumerate(buttons)]},ensure_ascii=False)


class Engine:
    def __init__(self, db, ai, config):
        self.db, self.ai, self.config = db, ai, config
        self.searches = {}
        self.flight_board = SHARED_BOARD

    def consent_keyboard(self, settings=None):
        settings=self.db.settings() if settings is None else settings
        return keyboard([("Согласен",{"action":"agree","version":settings['consent_version']})])

    def normal_keyboard(self):
        # Пустая клавиатура убирает ранее показанные постоянные кнопки VK.
        return json.dumps({"one_time": True, "buttons": []})

    def receive(self, peer_id, user_id, event_key, text, attachments=None, payload=None, *, vk_cmid=0, vk_date=0):
        if peer_id != user_id or user_id <= 0:
            return None
        if self.db.one("SELECT id FROM requests WHERE event_key=?",(event_key,)):
            return None
        if attachments:
            # VK вставляет U+FFFC вместо вложений. Убираем невидимые символы
            # только по краям подписи, чтобы сохранить составные эмодзи.
            padding = ' \t\r\n\u00a0\u200b\u200c\u200d\u200e\u200f\u2060\ufeff'
            text = text.replace('\ufffc', '').strip(padding)
            if all(char.isspace() or char in padding + '\ufe0e\ufe0f' for char in text):
                text = ''
        try:
            control = json.loads(payload) if isinstance(payload,str) and len(payload)<=4096 else payload if isinstance(payload,dict) else {}
            if not isinstance(control,dict):
                control = {}
        except (ValueError,TypeError):
            control = {}
        commands = {"/оператор":"operator","оператор":"operator","сотрудник":"operator","связаться с сотрудником":"operator","/отозвать":"revoke","отозвать согласие":"revoke"}
        if text.strip().lower() in commands:
            control = {"action":commands[text.strip().lower()]}
        if control.get("action") not in ("agree","decline","revoke","operator","feedback","feedback_open"):
            control = {}
        elif control.get('action')=='agree':
            control={'action':'agree','version':str(control.get('version',''))[:100]}
        elif control.get('action') not in ('feedback','feedback_open'):
            control={'action':control['action']}
        if control.get('action') in ('feedback','feedback_open'):
            control={key:str(control.get(key,''))[:100] for key in ('action','token','rating','choice')}
        if not control and wants_staff(text):
            control={'action':'operator'}
        if not control and not attachments and is_typed_decline(text) and self.db.consent_offer(peer_id):
            control={'action':'decline'}
        if not control and not attachments and is_typed_consent(text):
            offer=self.db.consent_offer(peer_id)
            if offer:
                control={'action':'agree','version':offer['consent_prompt_version'],'source':'text','prompt_id':offer['id']}
        if not control and (urgent:=emergency(text[:4096])):
            control={'local_intent':urgent}
        if not control and not attachments and is_farewell(text):
            control={'local_intent':'farewell'}
        elif not control and not attachments and is_thanks(text):
            control={'local_intent':'thanks'}
        elif not control and not attachments and is_greeting(text):
            control={'local_intent':'greeting'}
        if control.get("action") in ("decline","revoke"):
            state='declined' if control['action']=='decline' else 'revoked'
            if self.db.conversation(peer_id,user_id)['consent_state']!=state:
                self.db.record_consent(peer_id,user_id,state,event_key)
        if len(text)>4096:
            text=text[:4096]
            if not control:
                control={'input_too_long':True}
        ident=self.db.enqueue(peer_id,user_id,event_key,text,attachments,json.dumps(control),vk_cmid=vk_cmid,vk_date=vk_date,is_feedback=control.get('action') in ('feedback','feedback_open'),protect=True)
        if ident is None:
            return None
        request = self.db.one("SELECT * FROM requests WHERE id=?",(ident,))
        if control.get("action") in ("decline","operator"):
            self.db.handoff(request,'consent_declined' if control['action']=='decline' else 'user_requested_operator')
        return request["id"]

    def is_own_reply(self, message):
        peer = int(message.get('peer_id') or 0)
        try:
            payload = message.get('payload') or {}
            payload = json.loads(payload) if isinstance(payload, str) else payload
            marker = payload.get('pulkovo_bot') if isinstance(payload, dict) else None
        except (ValueError, TypeError):
            marker = None
        for random_id in (message.get('random_id'), marker):
            if random_id and self.db.one('SELECT id FROM requests WHERE peer_id=? AND random_id=?', (peer, random_id)):
                return True
            if random_id and self.db.one('SELECT id FROM feedback_surveys WHERE peer_id=? AND random_id=?', (peer, random_id)):
                return True
        return False

    def receive_reply(self, message, event_key, *, expected_ticket_id=None, history_only=False):
        peer = int(message.get('peer_id') or 0)
        if not 0 < peer < 2_000_000_000 or message.get('from_id') != -self.config.group_id or self.is_own_reply(message):
            return False
        # VK явно сообщает ID сотрудника; неизвестные исходящие не считаем ответом человека.
        admin_id = int(message.get('admin_author_id') or 0)
        if admin_id <= 0:
            return False
        return self.db.staff_replied(peer,event_key,admin_id,int(message.get('conversation_message_id') or 0),int(message.get('date') or time.time()),expected_ticket_id=expected_ticket_id,text=message.get('text'),attachments=message.get('display_attachments'),history_only=history_only)

    def prepare(self, request, outcome, reply=None, *, reason="", card=None, decision=None, generation=None, usage=None, keys=None, include_links=False, answer_cards=None):
        decision, usage = decision or {}, usage or {}
        intro=''
        session_intro=self.db.settings().get('session_intro',SESSION_INTRO).strip()
        if reply and outcome in ('answer','clarify','greeting','handoff'):
            reply = without_opening_greeting(reply)
        if reply and request.get('_courtesy_notice'):
            reply = COURTESY_TEXT+'\n\n'+reply
        if keys is None and reply and ((outcome=='answer' and card) or include_links):
            keys=reply_keyboard(reply,self.db.all("SELECT value,label,visibility FROM resources WHERE visibility='public'"))
        if reply and outcome=='answer':
            feedback_keys=Feedback(self.db).offer_keyboard(request)
        else:
            feedback_keys=None
        if reply and outcome in ('answer','clarify','greeting','handoff','flight_info','consent_required','consent_accepted') and self.db.needs_session_intro(request):
            intro=session_intro
            if intro:
                reply=intro if outcome=='greeting' else intro+'\n\n'+reply
                if outcome=='greeting' and request.get('_courtesy_notice'):
                    reply+='\n\n'+COURTESY_TEXT
        self.db.execute("UPDATE requests SET status=?,outcome=?,reason=?,reply=?,intro_text=?,keyboard=?,card_id=?,card_version=?,topic=?,intent=?,tone=?,ai_generation=?,prompt_tokens=?,completion_tokens=?,updated_at=? WHERE id=? AND coalesce(reason,'')<>'bot_disabled'", (
            "ready" if reply else "done",outcome,reason,reply,intro,keys or self.normal_keyboard(),card["id"] if card else None,card["version"] if card else None,card["topic"] if card else decision.get("topic"),str(decision.get("intent",""))[:250],decision.get("tone"),generation,int(usage.get("prompt_tokens",0)),int(usage.get("completion_tokens",0)),time.time(),request["id"]))
        self.db.execute('UPDATE requests SET answer_cards=? WHERE id=?',(json.dumps(answer_cards or [],ensure_ascii=False),request['id']))
        self.db.execute('UPDATE requests SET feedback_keyboard=? WHERE id=?',(feedback_keys or '',request['id']))
        self.db.refresh_ticket_topics(request['peer_id'])
        if outcome=='consent_required':
            shown=json.loads(json.loads(keys)['buttons'][0][0]['action']['payload'])['version']
            self.db.execute('UPDATE requests SET consent_prompt_version=?,consent_prompt_generation=? WHERE id=?',
                (shown,self.db.conversation(request['peer_id'])['generation'],request['id']))

    def to_human(self, request, reason, decision=None, usage=None, card=None, reply=None, *, include_links=False):
        self.db.handoff(request,reason)
        self.prepare(request,"handoff",reply or self.db.setting("handoff_text"),reason=reason,decision=decision,usage=usage,card=card,include_links=include_links)

    def reserve_ai(self, request, protection):
        peer = request['peer_id']
        reason = protection.reserve_ai(peer)
        if reason == 'global_ai_budget':
            self.to_human(request, reason)
        elif reason:
            self.prepare(request, 'rate_limited', AI_LIMIT_TEXT if protection.notice(peer, reason) else None, reason=reason)
        return not reason

    def thank(self, request, generation, usage=None):
        self.db.execute('UPDATE conversations SET clarification_count=0 WHERE peer_id=?',(request['peer_id'],))
        self.prepare(request,'thanks',THANKS_TEXT,generation=generation,usage=usage)

    def process(self, request):
        current=self.db.one('SELECT status FROM requests WHERE id=?',(request['id'],))
        if not current or current['status'] not in ('pending','processing'):
            return
        start = time.monotonic()
        peer = request["peer_id"]
        stage = 'input'
        usage = {'prompt_tokens':0,'completion_tokens':0}
        generation = None
        try:
            action = json.loads(request["payload"] or "{}").get("action")
            if action == 'feedback_open':
                payload=json.loads(request['payload'])
                if payload.get('choice'):
                    result=Feedback(self.db).respond(peer,payload.get('token',''),payload['choice'])
                    replies={
                        'no':'Что осталось непонятным или нерешенным? Напишите, и я постараюсь помочь 🙂',
                        'more':'Чем еще могу помочь?',
                        'unavailable':Feedback(self.db).button_notice(peer,payload.get('token','')) if result=='unavailable' else '',
                    }
                    keys=json.dumps({'inline':True,'buttons':[[rating_button(payload['token'])]]},ensure_ascii=False) if result=='no' else None
                    self.prepare(request,'feedback_confirmation_'+result,replies.get(result),keys=keys,
                                 generation=self.db.conversation(peer)['generation'])
                    return
                opened=Feedback(self.db).open(peer,json.loads(request['payload']).get('token',''))
                self.prepare(request,'feedback_open' if opened else 'feedback_unavailable',
                             None if opened else Feedback(self.db).button_notice(peer,payload.get('token','')))
                return
            if action == 'feedback':
                result=Feedback(self.db).vote(peer,json.loads(request['payload']))
                self.prepare(request,'feedback' if result=='accepted' else 'feedback_'+result,FEEDBACK_THANKS_TEXT if result=='accepted' else None)
                return
            settings = self.db.settings()
            if action == "revoke":
                self.prepare(request,"consent_revoked","Согласие отозвано. Новые сообщения не будут передаваться ИИ. Для обращения к сотруднику напишите /оператор.",keys=self.consent_keyboard())
                return
            if action in ("operator","decline"):
                self.to_human(request,"consent_declined" if action=="decline" else "user_requested_operator")
                return
            if action == "agree":
                payload=json.loads(request['payload'])
                version = payload.get("version","")
                offer=self.db.consent_offer(peer)
                stale_text=payload.get('source')=='text' and (not offer or offer['id']!=payload.get('prompt_id'))
                if not consent_configured(settings) or version != settings["consent_version"] or stale_text:
                    self.prepare(request,"consent_required","Условия согласия обновлены или ещё не опубликованы.\n\n" + consent_message(settings),keys=self.consent_keyboard(settings))
                    return
                accepted=self.db.record_consent(peer,request["user_id"],"accepted",request["event_key"],text_snapshot=offer['reply'] if offer else None,expected_version=version)
                if not accepted:
                    settings=self.db.settings()
                    self.prepare(request,'consent_required',consent_message(settings),keys=self.consent_keyboard(settings))
                    return
                message = "Задайте интересующий Вас вопрос, я постараюсь помочь!"
                if self.db.conversation(peer)["human_mode"]:
                    message = "Согласие сохранено. Ваш диалог остаётся у сотрудника до завершения обращения."
                elif self.db.conversation(peer)['bot_paused_until']>time.time():
                    message = 'Согласие сохранено. Автоматические ответы временно отключены. При необходимости напишите /оператор.'
                self.prepare(request,"consent_accepted",message)
                return
            intent=json.loads(request['payload'] or '{}').get('local_intent')
            urgent=intent if intent in ('emergency_child','emergency_safety') else emergency(request['text'])
            if urgent=='emergency_child':
                self.prepare(request,'emergency_guidance',emergency_reply(urgent),reason=urgent)
                return
            if urgent:
                self.to_human(request,urgent,reply=emergency_reply(urgent))
                return
            conversation = self.db.conversation(peer)
            if conversation["human_mode"]:
                self.prepare(request,"human_mode",reason="awaiting_operator")
                return
            if conversation['bot_paused_until']>time.time():
                self.prepare(request,'bot_paused',reason='bot_paused')
                return
            protection=Protection(self.db)
            if json.loads(request['payload'] or '{}').get('input_too_long'):
                self.prepare(request,'input_rejected',TOO_LONG_TEXT if protection.notice(peer,'message_size') else None,reason='message_size')
                return
            if json.loads(request['payload'] or '{}').get('local_intent')=='farewell' and conversation['consent_state']!='unknown':
                self.db.execute('UPDATE conversations SET clarification_count=0 WHERE peer_id=?',(peer,))
                self.prepare(request,'farewell',FAREWELL_TEXT,generation=conversation['generation'])
                return
            if json.loads(request['payload'] or '{}').get('local_intent')=='thanks' and conversation['consent_state']!='unknown':
                self.thank(request,conversation['generation'])
                return
            if not self.db.allowed(peer):
                if not consent_configured(settings):
                    self.to_human(request,"consent_not_configured")
                else:
                    self.prepare(request,"consent_required",consent_message(settings),keys=self.consent_keyboard(settings))
                return
            if json.loads(request['payload'] or '{}').get('local_intent')=='greeting':
                self.prepare(request,'greeting',GREETING_PROMPT,generation=conversation['generation'])
                return
            if instruction_attack(request['text']):
                self.prepare(request,'input_rejected',UNSAFE_TEXT if protection.notice(peer,'instruction_attempt') else None,reason='instruction_attempt')
                return
            moderation = analyze(request['text'])
            if moderation.notify:
                if moderation.local_intent == 'profanity' and not json.loads(request['attachments']):
                    self.prepare(request,'input_rejected',COURTESY_TEXT,reason='profanity')
                    return
                request = dict(request, _courtesy_notice=True)
                if not json.loads(request['attachments']):
                    if moderation.local_intent == 'thanks':
                        self.thank(request,conversation['generation'])
                        return
                    if moderation.local_intent in ('greeting','farewell'):
                        self.prepare(request,moderation.local_intent,
                            GREETING_PROMPT if moderation.local_intent == 'greeting' else FAREWELL_TEXT,
                            generation=conversation['generation'])
                        return
            attachments = json.loads(request['attachments'])
            if not attachments and is_emoji_only(request['text']):
                self.prepare(request,'reaction','Чем могу Вам помочь?',reason='emoji_without_question',generation=conversation['generation'])
                return
            if not attachments and request['text'].strip():
                attachments = self.db.pending_photo(request, conversation['generation'])
            conversational_media={'sticker','audio_message','audio','video','video_message'}
            if attachments and not request['text'].strip() and all(a.get('type') in conversational_media for a in attachments):
                self.prepare(request,'attachment_help','Чем могу Вам помочь?',reason='media_without_question',generation=conversation['generation'])
                return
            # A caption remains a question; unsupported media is never sent to the model.
            attachments=[a for a in attachments if a.get('type') not in conversational_media]
            if len(attachments)>3 or any(a.get('type')!='photo' for a in attachments):
                self.prepare(request,'attachment_help','Пока я могу прочитать текст и фотографии. Напишите Ваш вопрос текстом или отправьте до трех фотографий.',reason='unsupported_attachment',generation=conversation['generation'])
                return
            history = self.db.history(peer)
            if attachments and not request['text'].strip():
                if conversation['clarification_count'] >= int(settings['max_clarifications']):
                    self.to_human(request,'clarification_limit')
                else:
                    self.db.execute('UPDATE conversations SET clarification_count=clarification_count+1 WHERE peer_id=?',(peer,))
                    self.prepare(request,'clarify','Какой вопрос Вас интересует?',
                        reason='awaiting_photo_question',generation=conversation['generation'])
                return
            generation = conversation['generation']
            guard = lambda: self.db.allowed(peer,generation) and consent_configured(self.db.settings()) and self.db.one("SELECT 1 FROM requests WHERE id=? AND status IN ('pending','processing')",(request['id'],)) is not None
            usage = {'prompt_tokens':0,'completion_tokens':0}
            ai_reserved = False
            if not attachments:
                previous = previous_query(self.db, request, generation)
                if request.get('flight_query') and request['reason']=='flight_refresh':
                    query, interpret = json.loads(request['flight_query']), False
                else:
                    query, interpret = flight_input(request['text'],previous)
                if interpret:
                    stage = 'flight_intent'
                    if not self.config.external_user_data:
                        self.to_human(request, "external_processing_not_enabled")
                        return
                    if not self.reserve_ai(request, protection):
                        return
                    ai_reserved = True
                    query, extracted_usage = self.ai.flight_query(request['text'], previous, guard)
                    for key in usage:
                        usage[key] += int(extracted_usage.get(key, 0))
                    if not guard():
                        raise AccessStopped('Диалог изменен во время разбора вопроса')
                if query is not None:
                    stage = 'flight_board'
                    result = answer_query(query, self.flight_board)
                    if not self.db.allowed(peer, conversation['generation']) or not consent_configured(self.db.settings()):
                        self.prepare(request, 'cancelled', reason='state_changed_before_send')
                        return
                    if result.outcome == 'handoff':
                        notice = self.db.setting('handoff_text') + '\n\n' + result.text
                        self.to_human(request, result.reason, decision={'topic':'Рейсы'}, usage=usage,
                                      reply=notice, include_links=True)
                        return
                    self.db.execute('UPDATE requests SET flight_query=?,flight_valid_until=? WHERE id=?',
                        (json.dumps(result.query), result.valid_until, request['id']))
                    self.db.execute('UPDATE conversations SET clarification_count=0 WHERE peer_id=?', (peer,))
                    self.prepare(request, result.outcome, result.text, reason=result.reason,
                        decision={'topic':'Рейсы','intent':'flight_board'}, generation=conversation['generation'],include_links=True,usage=usage)
                    return
            if not self.config.external_user_data:
                self.to_human(request,"external_processing_not_enabled")
                return
            if not ai_reserved and not self.reserve_ai(request, protection):
                return
            stage = 'knowledge_base'
            cards = self.db.cards(eligible=True)
            if not cards:
                self.to_human(request,"no_published_cards")
                return
            descriptions = []
            for attachment in attachments:
                stage = 'image_download'
                image = download_image(attachment["url"],guard)
                stage = 'image_description'
                description, image_usage = self.ai.describe_image(image,request["text"],guard)
                descriptions.append(description)
                for key in usage:
                    usage[key] += int(image_usage.get(key,0))
            if descriptions and (not guard() or not self.db.save_image_descriptions(request,generation,descriptions)):
                raise AccessStopped('Обработка изображения отменена')
            if not request["text"].strip() and not descriptions:
                self.to_human(request,"empty_message")
                return
            strategy = settings["search_strategy"]
            stage = 'search'
            if strategy not in self.searches:
                self.searches[strategy] = searcher(strategy,self.db)
            query = "\n".join([request["text"]] + descriptions + [h["text"] for h in history] + [description for h in history for description in h.get('image_descriptions',[])])
            candidates = self.searches[strategy].select(query,cards,int(settings["search_limit"]))
            for card in candidates:
                card["rendered_answer"] = self.db.render_answer(card)
            stage = 'routing'
            decision = self.ai.route(request["text"],candidates,history,descriptions,guard)
            if strategy != "full" and needs_full_catalog(decision) and len(candidates) < len(cards):
                for key in usage:
                    usage[key] += int(decision.get("usage",{}).get(key,0))
                for card in cards:
                    card["rendered_answer"] = self.db.render_answer(card)
                candidates = cards
                stage = 'routing_full_catalog'
                decision = self.ai.route(request["text"],candidates,history,descriptions,guard)
            if descriptions and decision['action']=='handoff' and decision['kind']!='thanks' and decision.get('handoff_reason') not in STAFF_REASONS and conversation['clarification_count']<int(settings['max_clarifications']):
                # Для фото сначала выясняем вопрос, если модель лишь не нашла ответ.
                for key in usage:
                    usage[key] += int(decision.get("usage",{}).get(key,0))
                stage = 'photo_clarification'
                decision=self.ai.clarify_photo(request['text'],descriptions,history,guard)
            for key in usage:
                usage[key] += int(decision.get("usage",{}).get(key,0))
            if not guard():
                raise AccessStopped("Диалог изменён во время обработки")
            stage = 'prepare_reply'
            decision = protect_decision(decision,request['text'])
            chosen=selected_cards(decision,candidates)
            card=chosen[0] if chosen else None
            staff_card=next((c for c in chosen if c['action']=='handoff'),card)
            if decision['action']=='acknowledge' and decision['kind']=='thanks':
                self.thank(request,generation,usage)
            elif decision['action']=='courtesy':
                # Semantic fallback for insults missed by the local dictionary.
                request = dict(request, _courtesy_notice=False)
                self.prepare(request,'input_rejected',COURTESY_TEXT,reason='profanity',usage=usage)
            elif decision['action']=='off_topic' or decision.get('handoff_reason')=='out_of_scope' or decision.get('reason')=='courtesy_not_supported':
                self.prepare(request,'off_topic','Я помогаю с вопросами об аэропорте Пулково. Напишите, что Вас интересует.',reason='out_of_scope',generation=generation,usage=usage)
            elif reason := handoff_reason(decision,staff_card):
                self.to_human(request,reason,decision,usage,staff_card)
            elif decision["action"] == "clarify":
                if conversation["clarification_count"] >= int(settings["max_clarifications"]):
                    self.to_human(request,"clarification_limit",decision,usage)
                else:
                    self.db.execute("UPDATE conversations SET clarification_count=clarification_count+1 WHERE peer_id=?",(peer,))
                    self.prepare(request,"clarify",decision["question"],decision=decision,generation=generation,usage=usage)
            elif card:
                self.db.execute("UPDATE conversations SET clarification_count=0 WHERE peer_id=?",(peer,))
                choices=selections(decision)
                body=combined_reply(chosen,choices)
                if len(body)>3500:
                    self.prepare(request,'clarify','Какой из Ваших вопросов разобрать первым?',generation=generation,usage=usage)
                    return
                snapshots=[dict(card_id=c['id'],version=c['version'],answer_scope=choice.get('answer_scope','exact'),
                    **{k:choice[k] for k in ('fragment_ids','evidence_id') if k in choice}) for c,choice in zip(chosen,choices)]
                self.prepare(request,'answer',body,reason='general_guidance' if len(choices)==1 and choices[0].get('answer_scope')=='general' else '',
                    card=card,decision=decision,generation=generation,usage=usage,answer_cards=snapshots)
            else:
                self.to_human(request,"invalid_decision")
        except AccessStopped:
            self.prepare(request,"cancelled",reason="consent_or_dialogue_changed")
        except (AIError, ValueError, RuntimeError, KeyError, TypeError, IndexError, AttributeError) as exc:
            if isinstance(exc,AIError):
                for key in usage:
                    usage[key] += int(exc.usage.get(key,0))
            if generation is not None and (not self.db.allowed(peer,generation) or not consent_configured(self.db.settings())):
                self.prepare(request,'cancelled',reason='consent_or_dialogue_changed',usage=usage)
            elif (stage in ('image_download','image_description','photo_clarification')
                  and isinstance(exc,AIError) and exc.retryable
                  and conversation['clarification_count'] < int(settings['max_clarifications'])):
                self.db.execute('UPDATE conversations SET clarification_count=clarification_count+1 WHERE peer_id=?',(peer,))
                self.prepare(request,'clarify','Не удалось разобрать фото. Опишите, пожалуйста, что на нем.',
                             reason='photo_unavailable',generation=generation,usage=usage)
            else:
                reason = "ai_temporarily_unavailable" if isinstance(exc, AIError) and exc.retryable else "processing_error"
                self.to_human(request, reason, usage=usage)
            record_processing_error(self.db,request,exc,stage)
        finally:
            self.db.execute("UPDATE requests SET duration_ms=? WHERE id=?",(int((time.monotonic()-start)*1000),request["id"]))

    def claim(self):
        with self.db.connect() as con:
            con.lock_writes()
            row = con.execute("SELECT * FROM requests r WHERE status='pending' AND NOT EXISTS(SELECT 1 FROM requests p WHERE p.peer_id=r.peer_id AND p.id<r.id AND p.status IN ('pending','processing','ready','sending')) ORDER BY id LIMIT 1").fetchone()
            if not row:
                return None
            con.execute("UPDATE requests SET status='processing',updated_at=? WHERE id=?",(time.time(),row["id"]))
            return dict(row)

    def deliver(self, transport):
        with self.db.connect() as con:
            con.lock_writes()
            row = con.execute("SELECT * FROM requests WHERE status='ready' AND (send_attempts=0 OR updated_at<?) ORDER BY id LIMIT 1",(time.time()-10,)).fetchone()
            if not row:
                return False
            request = dict(row)
            con.execute("UPDATE requests SET status='sending' WHERE id=?",(request["id"],))
        if self.db.conversation(request['peer_id'])['bot_paused_until']>time.time() and request['outcome'] not in ('consent_revoked','consent_accepted','feedback','handoff','emergency_guidance'):
            self.db.execute("UPDATE requests SET status='cancelled',reply=NULL,reason='bot_paused' WHERE id=? AND status='sending'",(request['id'],))
            return True
        if request['outcome'] in ('thanks','greeting','farewell','staff_timeout','feedback_prompt') or request['outcome'].startswith('feedback_confirmation_'):
            current=self.db.conversation(request['peer_id'])
            superseded=request['outcome']=='staff_timeout' and self.db.one("SELECT 1 FROM requests WHERE peer_id=? AND id>? AND input_type!='service'",(request['peer_id'],request['id']))
            if current['human_mode'] or current['generation']!=request['ai_generation'] or superseded:
                self.db.execute("UPDATE requests SET status='cancelled',reply=NULL WHERE id=? AND status='sending'",(request['id'],))
                return True
        elif request["ai_generation"] is not None:
            refs=json.loads(request.get('answer_cards') or '[]')
            if not refs and request['card_id']:
                refs=[dict(card_id=request['card_id'],version=request['card_version'],answer_scope='general' if request['reason']=='general_guidance' else 'exact')]
            stale_card=False
            live=[]
            for ref in refs:
                current=self.db.one('SELECT * FROM cards WHERE id=?',(ref['card_id'],))
                if not current or current['status']!='published' or current['visibility']!='public' or current['version']!=ref['version']:
                    stale_card=True
                    break
                try:
                    current['rendered_answer']=self.db.render_answer(current)
                    live.append(current)
                except ValueError:
                    stale_card=True
                    break
            if refs and not stale_card:
                try:
                    rendered=combined_reply(live,refs)
                except ValueError:
                    rendered=''
                    stale_card=True
                body=request['reply']
                prefix=request['intro_text']+'\n\n' if request.get('intro_text') else ''
                stale_card=stale_card or bool(prefix and not body.startswith(prefix))
                if prefix and body.startswith(prefix):
                    body=body[len(prefix):]
                expected={rendered,without_opening_greeting(rendered)}
                expected|={COURTESY_TEXT+'\n\n'+answer for answer in expected}
                stale_card=stale_card or body not in expected
            permitted = self.db.allowed(request["peer_id"],request["ai_generation"]) and consent_configured(self.db.settings())
            if not permitted or stale_card:
                self.db.execute("UPDATE requests SET status='cancelled',reason='state_changed_before_send' WHERE id=? AND status='sending'",(request["id"],))
                self.db.handoff(request,"state_changed_before_send")
                if permitted:
                    # Replace the obsolete answer with a normal, retryable
                    # handoff notice instead of silently switching control.
                    with self.db.connect() as con:
                        con.lock_writes()
                        con.execute('UPDATE requests SET random_id=?,send_attempts=0,error=NULL WHERE id=?',
                                    (message_random_id(con),request['id']))
                    self.prepare(request,'handoff',self.db.setting('handoff_text'),reason='state_changed_before_send')
                transport.mark_human(request["peer_id"])
                return True
        try:
            if request['outcome']=='feedback_prompt':
                result, sent_at=Feedback(self.db).check_prompt(request,transport.api,self)
                if result=='already_sent':
                    Feedback(self.db).record_bot_delivery(request,now=sent_at)
                    return True
                if result=='cancel':
                    self.db.execute("UPDATE requests SET status='cancelled',reason='confirmation_outdated',updated_at=? WHERE id=? AND status='sending'",(time.time(),request['id']))
                    return True
                if result=='retry':
                    raise RuntimeError('Confirmation preflight unavailable')
                with self.db.connect() as con:
                    con.lock_writes()
                    track_prompt(con,request,time.time())
            if request.get('flight_valid_until') and time.time() >= request['flight_valid_until']:
                # A queued/retried VK message must refresh operational data before sending.
                self.db.execute("UPDATE requests SET status='pending',reply=NULL,reason='flight_refresh',flight_valid_until=NULL WHERE id=? AND status='sending'", (request['id'],))
                return True
            if not self.db.one("SELECT 1 FROM requests WHERE id=? AND status='sending'", (request['id'],)):
                return True
            transport.send(request["peer_id"],display_reply(request["reply"],request["keyboard"]),request["keyboard"],request["random_id"])
        except Exception:
            attempts = request["send_attempts"]+1
            self.db.execute("UPDATE requests SET status=?,send_attempts=?,error='Ошибка отправки VK',updated_at=? WHERE id=? AND status='sending'",("failed" if attempts>=3 else "ready",attempts,time.time(),request["id"]))
            if attempts >= 3 and not request['outcome'].startswith('feedback') and request['outcome'] not in ('staff_timeout','emergency_guidance'):
                self.db.handoff(request,"delivery_failed")
                transport.mark_human(request["peer_id"])
        else:
            Feedback(self.db).record_bot_delivery(request)
            if request["outcome"] == "handoff":
                transport.mark_human(request["peer_id"])
        return True

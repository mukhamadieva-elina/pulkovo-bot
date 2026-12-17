"""Recover recent unanswered messages when Long Poll misses an event."""

import logging
import time

from .attachments import normalize_attachments
from .vk_staff import StaffReplySync

LOOKBACK = 24 * 60 * 60
POLL_INTERVAL = 30


def receive_message(engine, message):
    peer = message.get('peer_id')
    cmid = message.get('conversation_message_id')
    identity = cmid or message.get('id')
    if (type(peer) is not int or not 0 < peer < 2_000_000_000
            or message.get('from_id') != peer or type(identity) is not int or identity <= 0):
        return None
    key = f'{engine.config.group_id}:{peer}:{identity}'
    return engine.receive(peer, peer, key, message.get('text', ''),
        normalize_attachments(message.get('attachments', [])), message.get('payload'),
        vk_cmid=int(cmid or 0), vk_date=int(message.get('date') or 0))


class IncomingSync:
    def __init__(self, db, engine, api):
        self.db, self.engine, self.api = db, engine, api
        self.offset = 0

    def _checkpoint(self, peer, cmid, now):
        self.db.execute('''INSERT INTO vk_incoming_checkpoints(peer_id,last_cmid,checked_at)
            VALUES (?,?,?) ON CONFLICT(peer_id) DO UPDATE
            SET last_cmid=greatest(vk_incoming_checkpoints.last_cmid,excluded.last_cmid),
                checked_at=excluded.checked_at''', (peer, cmid, now))

    def sync_peer(self, peer, *, now=None, stop=None):
        now = time.time() if now is None else now
        checkpoint = self.db.one('SELECT last_cmid FROM vk_incoming_checkpoints WHERE peer_id=?', (peer,))
        floor = checkpoint['last_cmid'] if checkpoint else 0
        closed = self.db.one('SELECT max(closed_at) closed_at FROM dialogue_sessions WHERE peer_id=?', (peer,))
        cutoff = max(now - LOOKBACK, (closed or {}).get('closed_at') or 0)
        incoming, newest, last_reply = {}, floor, None
        # Bound each scan; extremely long unanswered tails remain for the next scan.
        # Never advance the checkpoint on incomplete history or a failed API call.
        for offset in range(0, 500, 100):
            if stop is not None and stop.is_set():
                return 0
            result = self.api.messages.getHistory(peer_id=peer, count=100, offset=offset)
            items = result.get('items', [])
            boundary = False
            for item in items:
                cmid, date = item.get('conversation_message_id'), item.get('date')
                if (item.get('peer_id') != peer or type(cmid) is not int or cmid <= 0
                        or type(date) is not int or date > now + 60):
                    continue
                newest = max(newest, cmid)
                if cmid <= floor or date < cutoff:
                    boundary = True
                    break
                if item.get('from_id') == -self.engine.config.group_id:
                    last_reply = item
                    boundary = True
                    break
                if item.get('from_id') == peer and not item.get('action'):
                    incoming[cmid] = item
            if boundary or len(items) < 100:
                break
        else:
            logging.warning('Сверка входящих VK: слишком длинная история, обработка отложена (peer=%s).', peer)
            return 0
        recovered = 0
        if incoming and last_reply is not None:
            # A missed staff event must restore staff ownership before new input.
            StaffReplySync(self.db, self.engine, self.api).receive(last_reply)
        for cmid, item in sorted(incoming.items()):
            if stop is not None and stop.is_set():
                return recovered
            # The same event key is used by Long Poll and history recovery.
            if receive_message(self.engine, item) is not None:
                recovered += 1
                logging.info('Восстановлено входящее сообщение VK: peer=%s, cmid=%s.', peer, cmid)
        self._checkpoint(peer, newest, now)
        return recovered

    def sync_recent(self, stop, *, now=None):
        now = time.time() if now is None else now
        # Include read messages: opening the chat in VK must not hide a missed event.
        candidates = {}
        for _ in range(3):
            if stop.is_set():
                return 0
            result = self.api.messages.getConversations(count=100, offset=self.offset, filter='all')
            items = result.get('items', [])
            for item in items:
                peer = item.get('conversation', {}).get('peer', {})
                last = item.get('last_message', {})
                ident = peer.get('id')
                if (peer.get('type') == 'user' and type(ident) is int and 0 < ident < 2_000_000_000
                        and last.get('from_id') == ident and last.get('date', 0) >= now - LOOKBACK):
                    candidates[ident] = last.get('conversation_message_id', 0)
            self.offset += len(items)
            if len(items) < 100 or self.offset >= result.get('count', self.offset):
                self.offset = 0
                break
        checkpoints = {row['peer_id']:row for row in self.db.all('SELECT * FROM vk_incoming_checkpoints')}
        due = [peer for peer, cmid in candidates.items()
               if cmid > checkpoints.get(peer, {}).get('last_cmid', 0)]
        due.sort(key=lambda peer:checkpoints.get(peer, {}).get('checked_at', 0))
        recovered = 0
        for peer in due[:20]:
            if stop.is_set():
                break
            try:
                recovered += self.sync_peer(peer, now=now, stop=stop)
            except Exception:
                logging.warning('Не удалось сверить входящие сообщения VK (peer=%s); повтор в следующем цикле.', peer)
            # Leave API capacity to outgoing answers and Long Poll.
            stop.wait(0.5)
        return recovered

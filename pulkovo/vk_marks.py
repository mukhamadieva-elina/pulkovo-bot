"""Synchronize staff-control flags in VK; never send passenger messages."""

import logging
import time

import requests
import vk_api


class ConversationMarkSync:
    def __init__(self, db, api, group_id):
        self.db, self.api, self.group_id = db, api, group_id

    def sync_peer(self, peer_id):
        # Re-read after selecting the batch: ownership may already have changed.
        row = self.db.one('''SELECT * FROM vk_conversation_marks WHERE peer_id=?
            AND applied_revision!=revision AND retry_at<=?''', (peer_id,time.time()))
        if not row:
            return False
        try:
            result = self.api.messages.markAsImportantConversation(
                peer_id=peer_id, important=row['important'], group_id=self.group_id)
            if result != 1:
                raise RuntimeError('VK did not confirm the conversation mark')
        except (requests.RequestException, vk_api.exceptions.VkApiError, RuntimeError):
            delay = min(300,5 * 2 ** min(row['attempts'],6))
            self.db.execute('''UPDATE vk_conversation_marks SET attempts=attempts+1,retry_at=?
                WHERE peer_id=? AND revision=?''', (time.time()+delay,peer_id,row['revision']))
            logging.warning('Не удалось обновить отметку «Важное» в VK; изменение сохранено для повтора.')
            return False
        # A concurrent handoff/resume keeps its new revision pending. A single
        # worker writes VK flags, so older requests cannot overtake newer ones.
        with self.db.connect() as con:
            return bool(con.execute('''UPDATE vk_conversation_marks
                SET applied_revision=?,attempts=0,retry_at=0 WHERE peer_id=? AND revision=?''',
                (row['revision'],peer_id,row['revision'])).rowcount)

    def sync_pending(self, stop):
        changed = 0
        rows = self.db.all('''SELECT peer_id FROM vk_conversation_marks
            WHERE applied_revision!=revision AND retry_at<=?
            ORDER BY retry_at,peer_id LIMIT 20''', (time.time(),))
        for row in rows:
            if stop.is_set():
                break
            changed += int(self.sync_peer(row['peer_id']))
            if stop.wait(.4):
                break
        return changed

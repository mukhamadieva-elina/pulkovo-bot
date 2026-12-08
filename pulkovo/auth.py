"""One local administrator account with revocable signed sessions."""

import hashlib
import hmac
import secrets
import time

ITERATIONS = 600_000


def password_hash(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac('sha256',password.encode(),salt,ITERATIONS)
    return f'pbkdf2_sha256${ITERATIONS}${salt.hex()}${digest.hex()}'


def password_matches(password, encoded):
    if not isinstance(password,str) or len(password)>1024:
        return False
    try:
        algorithm, count, salt, digest = encoded.split('$')
        if algorithm!='pbkdf2_sha256' or not 600_000<=int(count)<=2_000_000:
            return False
        calculated = hashlib.pbkdf2_hmac('sha256',password.encode(),bytes.fromhex(salt),int(count))
        return hmac.compare_digest(calculated,bytes.fromhex(digest))
    except (ValueError,TypeError):
        return False


class AdminAccount:
    def __init__(self,db,initial_password=''):
        self.db = db
        if not self.current():
            if not initial_password:
                raise RuntimeError('Для первого запуска задайте ADMIN_PASSWORD.')
            encoded = password_hash(initial_password)
            db.execute('INSERT INTO admin_account(id,password_hash,updated_at) VALUES (1,?,?) ON CONFLICT DO NOTHING',(encoded,time.time()))

    def current(self):
        return self.db.one('SELECT * FROM admin_account WHERE id=1')

    def authenticate(self,username,password):
        row = self.current()
        valid = password_matches(password,row['password_hash'])
        return row['version'] if valid and username=='admin' else None

    def change_password(self,current,new,confirmation,expected_version):
        row = self.current()
        if row['version']!=expected_version or not password_matches(current,row['password_hash']):
            raise ValueError('Текущий пароль неверен или уже изменен. Войдите заново и повторите.')
        if not 12<=len(new)<=128:
            raise ValueError('Новый пароль должен содержать от 12 до 128 символов.')
        if new!=confirmation:
            raise ValueError('Новые пароли не совпадают.')
        if current==new:
            raise ValueError('Новый пароль должен отличаться от текущего.')
        encoded = password_hash(new)
        with self.db.connect() as con:
            con.lock_writes()
            updated = con.execute('UPDATE admin_account SET password_hash=?,version=version+1,updated_at=? WHERE id=1 AND version=?',
                (encoded,time.time(),expected_version)).rowcount
            if not updated:
                raise ValueError('Пароль уже изменен. Войдите заново.')
            con.execute("INSERT INTO audit(action,target,created_at) VALUES ('admin_password_changed','admin',?)",(time.time(),))
        return expected_version+1

    def reset_password(self,new,confirmation):
        """Local server operator recovery; never accepts passwords in CLI arguments."""
        if not 12<=len(new)<=128 or new!=confirmation:
            raise ValueError('Нужны совпадающие пароли длиной от 12 до 128 символов.')
        encoded=password_hash(new)
        with self.db.connect() as con:
            con.lock_writes()
            con.execute('UPDATE admin_account SET password_hash=?,version=version+1,updated_at=? WHERE id=1',(encoded,time.time()))
            con.execute("INSERT INTO audit(action,target,created_at) VALUES ('admin_password_reset','admin',?)",(time.time(),))

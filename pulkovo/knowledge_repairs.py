"""Apply reviewed, content-addressed KB corrections without overwriting later edits."""
import hashlib
import re


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def apply_repairs(db, repairs):
    results=[]
    for item in repairs:
        rows=db.all('SELECT * FROM cards WHERE title=? AND visibility=\'public\'',(item['title'],))
        if len(rows)!=1:
            results.append((item['title'],'not_unique'));continue
        card=rows[0]
        if db.render_answer(card)==item['answer']:
            results.append((card['id'],'already_applied'));continue
        if digest(card['answer'])!=item['old_sha256']:
            results.append((card['id'],'changed_since_review'));continue
        # Keep publication status and dynamic resource references; retain full version history.
        for email in re.findall(r'[\w.+-]+@[\w.-]+\.[a-z]{2,}',item['answer']):
            db.execute("INSERT INTO resources(key,value,visibility,label) VALUES (?,?,'public',?) ON CONFLICT DO NOTHING",('contact_'+digest(email)[:12],email,'Стол находок: электронная почта'))
        db.save_card(card|{'answer':item['answer'],'issues':[]},card['id'],card['version'],editor_resources={})
        results.append((card['id'],'updated'))
    return results

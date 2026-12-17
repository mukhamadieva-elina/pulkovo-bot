"""Track reply keyboards so the next answer can dismiss them without deleting messages."""


def track_prompt(con, request, now):
    if request['outcome']=='feedback_prompt':
        con.execute('INSERT INTO feedback_prompts(request_id,created_at) VALUES (?,?) ON CONFLICT DO NOTHING',
                    (request['id'],now))

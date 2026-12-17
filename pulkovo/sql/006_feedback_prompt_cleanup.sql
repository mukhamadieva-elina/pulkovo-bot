CREATE TABLE feedback_prompt_cleanup (
 request_id BIGINT PRIMARY KEY REFERENCES requests(id) ON DELETE CASCADE,
 vk_message_id BIGINT NOT NULL DEFAULT 0,
 state TEXT NOT NULL DEFAULT 'visible' CHECK(state IN ('visible','pending','deleted','failed')),
 attempts BIGINT NOT NULL DEFAULT 0,
 retry_at DOUBLE PRECISION NOT NULL DEFAULT 0,
 deleted_at DOUBLE PRECISION,
 keyboard_cleared_at DOUBLE PRECISION,
 created_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX feedback_prompt_cleanup_pending ON feedback_prompt_cleanup(retry_at) WHERE state='pending';

-- Adopt only prompts still awaiting the next passenger message at upgrade time.
INSERT INTO feedback_prompt_cleanup(request_id,created_at)
SELECT r.id,r.updated_at FROM requests r
WHERE r.outcome='feedback_prompt' AND r.status='sent'
AND NOT EXISTS (SELECT 1 FROM requests n WHERE n.peer_id=r.peer_id AND n.id>r.id AND n.input_type!='service');

ALTER TABLE requests ADD COLUMN feedback_keyboard TEXT NOT NULL DEFAULT '';
ALTER TABLE feedback_surveys ADD COLUMN prompt_request_id BIGINT REFERENCES requests(id);

-- Retain historical deletion timestamps, but remove the deletion queue entirely.
ALTER TABLE feedback_prompt_cleanup RENAME TO feedback_prompts;
DROP INDEX feedback_prompt_cleanup_pending;
ALTER TABLE feedback_prompts
 DROP COLUMN state,
 DROP COLUMN attempts,
 DROP COLUMN retry_at,
 DROP COLUMN vk_message_id;

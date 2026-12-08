ALTER TABLE feedback_surveys ADD COLUMN manual_requested BIGINT NOT NULL DEFAULT 0
    CHECK(manual_requested IN (0,1));

UPDATE feedback_surveys SET text='Насколько полезной была помощь бота?

Выберите оценку от 1 до 5 ⭐'
WHERE status='pending' AND attempted_at IS NULL AND rating_scale='stars';
